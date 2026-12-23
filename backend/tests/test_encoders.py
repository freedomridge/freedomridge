"""CLIP tower loading regressions (issue #5); no model downloads required."""

import ast
import io
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from PIL import Image

from backend import encoders
from backend.tests.test_patch_vectors import tiny_clip  # noqa: F401  (a fixture)


@pytest.fixture(autouse=True)
def empty_caches(monkeypatch):
    monkeypatch.setattr(encoders, '_cache', {})
    monkeypatch.setattr(encoders, '_image_cache', {})


def image_bytes():
    buffer = io.BytesIO()
    Image.new('RGB', (8, 8)).save(buffer, format='PNG')
    return buffer.getvalue()


@pytest.mark.parametrize('tower', ['text', 'vision'])
async def test_explicit_tower_config_and_cached_projected_embedding(monkeypatch, tower):
    """The lean backend CI must guard the config argument even without ML extras."""
    config = object()
    config_class = Mock()
    config_class.from_pretrained.return_value = config
    vector = Mock()
    vector.tolist.return_value = [0.25, -0.5]
    model = Mock(return_value=SimpleNamespace(**{f'{"text" if tower == "text" else "image"}_embeds': [vector]}))
    model_class = Mock()

    def load(checkpoint, *, config, use_kernels):
        # A missing/wrong config reproduces the production loading failure.
        assert config is config_class.from_pretrained.return_value
        return SimpleNamespace(eval=lambda: model)

    model_class.from_pretrained.side_effect = load
    processor_class = Mock()
    processor_class.from_pretrained.return_value = Mock(return_value={'input': object()})
    prefix = 'Text' if tower == 'text' else 'Vision'
    processor_name = 'CLIPTokenizer' if tower == 'text' else 'CLIPImageProcessor'
    monkeypatch.setitem(sys.modules, 'torch', SimpleNamespace(no_grad=nullcontext))
    monkeypatch.setitem(
        sys.modules,
        'transformers',
        SimpleNamespace(
            **{
                f'CLIP{prefix}Config': config_class,
                f'CLIP{prefix}ModelWithProjection': model_class,
                processor_name: processor_class,
            },
        ),
    )
    for _ in range(2):
        if tower == 'text':
            assert await encoders.encode_text('a mountain', 'clip-ViT-L-14') == [0.25, -0.5]
        else:
            assert await encoders.encode_image(image_bytes(), 'clip-ViT-L-14') == [0.25, -0.5]
    checkpoint = 'openai/clip-vit-large-patch14'
    config_class.from_pretrained.assert_called_once_with(checkpoint)
    model_class.from_pretrained.assert_called_once_with(checkpoint, config=config, use_kernels=False)
    processor_class.from_pretrained.assert_called_once_with(checkpoint)
    assert model.call_count == 2


def test_real_towers_match_full_clip_checkpoint(tmp_path, monkeypatch):
    """With ML extras installed, check actual config extraction, projection weights and image preprocessing."""
    torch = pytest.importorskip('torch')
    transformers = pytest.importorskip('transformers')
    config = transformers.CLIPConfig(
        text_config={
            'vocab_size': 16,
            'hidden_size': 8,
            'intermediate_size': 16,
            'num_hidden_layers': 1,
            'num_attention_heads': 2,
            'projection_dim': 4,
        },
        vision_config={
            'hidden_size': 8,
            'intermediate_size': 16,
            'num_hidden_layers': 1,
            'num_attention_heads': 2,
            'image_size': 8,
            'patch_size': 4,
            'projection_dim': 4,
        },
        projection_dim=4,
    )
    model = transformers.CLIPModel(config).eval()
    model.save_pretrained(tmp_path)
    # A real saved processor, so the server's own resize/crop/normalize path runs.
    processor = transformers.CLIPImageProcessor(size={'shortest_edge': 8}, crop_size={'height': 8, 'width': 8})
    processor.save_pretrained(tmp_path)
    image = Image.new('RGB', (12, 10), (200, 30, 30))
    buffer = io.BytesIO()
    image.save(buffer, format='PNG')
    text_inputs = {'input_ids': torch.tensor([[1, 3, 2]])}
    image_inputs = processor(images=image, return_tensors='pt')
    monkeypatch.setattr(
        transformers.CLIPTokenizer,
        'from_pretrained',
        lambda *args: lambda *args, **kwargs: text_inputs,
    )
    with torch.no_grad():
        # transformers 5 returns the model output, with the projected embedding as pooler_output.
        expected_text = model.get_text_features(**text_inputs).pooler_output[0].tolist()
        expected_image = model.get_image_features(**image_inputs).pooler_output[0].tolist()
    # The towers and CLIPModel compute the same values through separate modules, so float noise
    # varies by CPU (3.6e-7 relative locally, just over the default 1e-6 on a CI runner).
    assert encoders._encode_sync('a mountain', str(tmp_path)) == pytest.approx(expected_text, abs=1e-5)
    assert encoders._encode_image_sync(buffer.getvalue(), str(tmp_path)) == pytest.approx(expected_image, abs=1e-5)
    # Each tower loaded with its own config, not the parent CLIPConfig.
    assert type(encoders._cache[str(tmp_path)][1].config) is transformers.CLIPTextConfig
    assert type(encoders._image_cache[str(tmp_path)][1].config) is transformers.CLIPVisionConfig


async def test_a_failed_text_model_load_is_remembered_for_a_minute_and_a_loaded_one_for_good(monkeypatch):
    """No internet for the model's first download: the load is tried once for every search inside the minute after
    it failed (each answered the same 501 at once), and once more after it. A model that loaded is never forgotten."""
    clock = [1000.0]
    monkeypatch.setattr(encoders, '_now', lambda: clock[0])
    monkeypatch.setattr(encoders, '_failed', {})
    vector = Mock()
    vector.tolist.return_value = [0.25, -0.5]
    tokenizer_class = Mock()
    tokenizer_class.from_pretrained.side_effect = OSError('could not reach the model hub')
    monkeypatch.setitem(sys.modules, 'torch', SimpleNamespace(no_grad=nullcontext))
    monkeypatch.setitem(
        sys.modules,
        'transformers',
        SimpleNamespace(
            CLIPTextConfig=Mock(),
            CLIPTextModelWithProjection=Mock(
                from_pretrained=Mock(
                    return_value=SimpleNamespace(eval=lambda: Mock(return_value=SimpleNamespace(text_embeds=[vector]))),
                ),
            ),
            CLIPTokenizer=tokenizer_class,
        ),
    )

    async def refused() -> str:
        with pytest.raises(HTTPException) as answer:
            await encoders.encode_text('a tractor')
        assert answer.value.status_code == 501
        return answer.value.detail

    first = await refused()
    clock[0] += encoders.FAILED_LOAD_SECONDS - 1
    assert await refused() == first and tokenizer_class.from_pretrained.call_count == 1  # remembered: not tried again
    clock[0] += 2
    assert await refused() == first and tokenizer_class.from_pretrained.call_count == 2  # past the minute: tried again
    tokenizer_class.from_pretrained.side_effect = None
    tokenizer_class.from_pretrained.return_value = Mock(return_value={'input': object()})
    assert await refused() == first and tokenizer_class.from_pretrained.call_count == 2  # inside the new minute
    clock[0] += encoders.FAILED_LOAD_SECONDS
    assert await encoders.encode_text('a tractor') == [0.25, -0.5]  # it loads now
    clock[0] += 10 * encoders.FAILED_LOAD_SECONDS
    assert await encoders.encode_text('a tractor') == [0.25, -0.5]
    assert tokenizer_class.from_pretrained.call_count == 3  # loaded once, and kept


def _load_server_text(checkpoint, image):
    encoders._encode_sync('a', checkpoint)


def _load_server_image(checkpoint, image):
    encoders._encode_image_sync(image_bytes(), checkpoint)


def _load_sdk_huggingface(checkpoint, image):
    from fridge.core.image_encoders import load_image_encoder

    load_image_encoder(checkpoint, 'huggingface')


def _load_sdk_sentence_transformers(checkpoint, image):
    from fridge.core.image_encoders import load_image_encoder

    load_image_encoder(checkpoint)


def _load_sdk_text(checkpoint, image):
    from fridge.core.text import encode_text

    encode_text('a', checkpoint)


def _load_sdk_patches(checkpoint, image):
    from fridge.core.patches import load_patch_model

    load_patch_model(checkpoint, revision=None)


def _load_sdk_demo(checkpoint, image):
    from fridge.synth.demo import _clip_image_embeddings

    _clip_image_embeddings([image])


def _load_examples(checkpoint, image):
    from examples._shared.importer import ClipEncoder

    ClipEncoder(SimpleNamespace(model=checkpoint, device='cpu'))([Image.open(image)])


@pytest.mark.parametrize(
    'load',
    [
        _load_server_text,
        _load_server_image,
        _load_sdk_huggingface,
        _load_sdk_sentence_transformers,
        _load_sdk_text,
        _load_sdk_patches,
        _load_sdk_demo,
        _load_examples,
    ],
)
def test_no_model_load_turns_hub_kernels_on(load, tiny_clip, tmp_path, monkeypatch):  # noqa: F811
    """transformers 5.25 turns hub kernels (code downloaded from the Hub when a model loads onto a GPU) on for a load
    that doesn't say. Each place that loads a model does so here for real, from a tiny checkpoint."""
    transformers = pytest.importorskip('transformers')
    if load in (_load_sdk_sentence_transformers, _load_sdk_text):
        pytest.importorskip('sentence_transformers')
    monkeypatch.delenv('USE_HUB_KERNELS', raising=False)  # which would turn them off for every load
    model, processor, _ = tiny_clip
    checkpoint = tmp_path / 'clip'
    model.save_pretrained(checkpoint)
    processor.save_pretrained(checkpoint)
    image = tmp_path / 'image.png'
    image.write_bytes(image_bytes())
    # The demo names its checkpoint itself: give it the tiny one.
    demo_checkpoint = 'openai/clip-vit-base-patch32'
    for cls in (transformers.CLIPModel, transformers.CLIPProcessor):
        original = cls.from_pretrained
        monkeypatch.setattr(
            cls,
            'from_pretrained',
            lambda name, *, original=original, **kwargs: original(
                str(checkpoint) if name == demo_checkpoint else name,
                **kwargs,
            ),
        )
    # Every load of a transformers model ends in this call.
    loaded = []
    set_use_kernels = transformers.PreTrainedModel.set_use_kernels

    def record(self, *args, **kwargs):
        set_use_kernels(self, *args, **kwargs)
        loaded.append(self)

    monkeypatch.setattr(transformers.PreTrainedModel, 'set_use_kernels', record)
    load(str(checkpoint), str(image))
    assert [model.use_kernels for model in loaded] == [False]


def test_every_model_load_in_the_source_says_use_kernels_false():
    """A load added later has to say it too, and then belongs in the test above."""
    root = Path(__file__).parents[2]
    loads = []
    for path in sorted(p for top in ('backend', 'python', 'examples') for p in (root / top).rglob('*.py')):
        if 'test' in path.name or 'tests' in path.parts:
            continue
        for call in ast.walk(ast.parse(path.read_text())):
            if not isinstance(call, ast.Call):
                continue
            name = ast.unparse(call.func)
            if name.endswith('SentenceTransformer') or ('Model' in name and name.endswith('.from_pretrained')):
                loads.append((f'{path.relative_to(root)}:{call.lineno}', ast.unparse(call)))
    assert len(loads) == 8, loads
    assert [
        where for where, call in loads if 'use_kernels=False' not in call and "'use_kernels': False" not in call
    ] == []
