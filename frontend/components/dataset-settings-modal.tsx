'use client';

import { segmentationLabelChoices } from '@/lib/labels';

import * as Dialog from '@radix-ui/react-dialog';
import { useEffect, useId, useRef, useState, useMemo, type ReactNode } from 'react';
import { Dataset, getDataset, updateDataset, getDatasetSchema, promoteField, demoteField, setFieldDescription, setFieldDisplayType, setFieldType, SegmentationConfig, saveOverlayConfig, notifySamplesMutated, noticeLevelRefusal, getDatasetAccess, getAccessCandidates, grantDatasetAccess, revokeDatasetAccess, readAgain, type DatasetMirror, type SchemaField, type DeclaredFieldType } from '@/lib/api';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { SAMPLE_COUNT_KEY } from '@/hooks/useSampleCount';
import { SegmentationSettingsPanel } from './SegmentationSettingsPanel';
import { Rocket } from 'lucide-react';
import Link from 'next/link';
import { useUser } from '@/contexts/UserContext';
import { IndexAdvisor } from './index-advisor';
import { ImageMetricsPanel } from './image-metrics-panel';
import { primaryHost } from './mirror-badge';
import { revertQuestion, versionMaker, type ViewChanges } from '@/lib/version-revert';
import { waitingFor } from '@/lib/job-status';
import { MAP_DIMS_CHANGING, MAP_DIMS_GROUP, MAP_DIMS_MIRROR, MAP_DIMS_NAMES, MAP_DIMS_SAVED_AT_ONCE, MAP_DIMS_UNREAD, choiceSentence, willRemoveWords, type MapDims } from '@/lib/map-layouts';
import { useChangeMapDims } from '@/hooks/useChangeMapDims';
import { EVERYONE_LEVELS, LEVELS, can, levelLabel, needsLevel, refusal, type AccessLevel } from '@/lib/access-level';

const API_BASE = '/api';

// Per-heatmap-field overlay display config (colormap / range / opacity), edited in the
// settings "Visualization" tab. Saves per dataset-field; applied to the grid composite
// and the sample-view canvas.
function HeatmapFieldRow({ datasetId, field, readOnly, onSaved }: {
    datasetId: number; field: SchemaField; readOnly?: boolean; onSaved: () => void;
}) {
    const cfg = field.config || {};
    const [colormap, setColormap] = useState(cfg.colormap || 'viridis');
    const [rangeMin, setRangeMin] = useState(cfg.range ? String(cfg.range[0]) : '');
    const [rangeMax, setRangeMax] = useState(cfg.range ? String(cfg.range[1]) : '');
    const [opacity, setOpacity] = useState<number>(cfg.opacity ?? 0.6);
    const [saving, setSaving] = useState(false);
    const [saved, setSaved] = useState(false);

    const save = async () => {
        setSaving(true);
        try {
            const payload: { colormap?: string; range?: [number, number]; opacity?: number } = { colormap, opacity };
            if (rangeMin !== '' && rangeMax !== '') payload.range = [Number(rangeMin), Number(rangeMax)];
            await saveOverlayConfig(datasetId, field.name, payload);
            onSaved();
            setSaved(true);
            setTimeout(() => setSaved(false), 1500);
        } finally {
            setSaving(false);
        }
    };

    return (
        <div className="p-3 bg-zinc-800/40 border border-zinc-700 rounded-lg space-y-2">
            <div className="text-sm font-medium text-zinc-200">{field.name}</div>
            <div className="grid grid-cols-[5rem_1fr] gap-x-3 gap-y-2 items-center text-xs">
                <label className="text-zinc-400">Colormap</label>
                <select value={colormap} disabled={readOnly} onChange={e => setColormap(e.target.value)}
                    className="w-40 bg-zinc-800 border border-zinc-700 rounded px-2 py-1 text-zinc-200 outline-none disabled:opacity-60">
                    {['viridis', 'magma', 'plasma', 'inferno', 'turbo', 'gray'].map(c => <option key={c} value={c}>{c}</option>)}
                </select>
                <label className="text-zinc-400">Range</label>
                <div className="flex items-center gap-2">
                    <input type="number" value={rangeMin} disabled={readOnly} onChange={e => setRangeMin(e.target.value)} placeholder="min"
                        className="w-20 bg-zinc-800 border border-zinc-700 rounded px-2 py-1 text-zinc-200 outline-none disabled:opacity-60" />
                    <span className="text-zinc-600">–</span>
                    <input type="number" value={rangeMax} disabled={readOnly} onChange={e => setRangeMax(e.target.value)} placeholder="max"
                        className="w-20 bg-zinc-800 border border-zinc-700 rounded px-2 py-1 text-zinc-200 outline-none disabled:opacity-60" />
                    <span className="text-zinc-600 hidden sm:inline">blank = use the heatmap&apos;s own range</span>
                </div>
                <label className="text-zinc-400">Opacity</label>
                <div className="flex items-center gap-2">
                    <input type="range" min={0} max={1} step={0.05} value={opacity} disabled={readOnly}
                        onChange={e => setOpacity(Number(e.target.value))} className="flex-1 max-w-[220px]" />
                    <span className="text-zinc-500 w-9 text-right">{opacity.toFixed(2)}</span>
                </div>
            </div>
            <div className="flex justify-end">
                <button onClick={save} disabled={saving || readOnly} title={readOnly ? needsLevel('edit') : undefined}
                    className="px-3 py-1 text-xs bg-cyan-700 hover:bg-cyan-600 text-white rounded disabled:opacity-50">
                    {saving ? 'Saving…' : saved ? 'Saved ✓' : 'Save'}
                </button>
            </div>
        </div>
    );
}

function HeatmapOverlayConfig({ datasetId, schema, readOnly, onSaved }: {
    datasetId: number; schema: SchemaField[]; readOnly?: boolean; onSaved: () => void;
}) {
    const heatmaps = schema.filter(f => f.type === 'heatmap');
    if (heatmaps.length === 0) return null;
    return (
        <div className="space-y-3">
            <div>
                <h3 className="text-sm font-semibold text-zinc-200">Heatmap Overlays</h3>
                <p className="text-xs text-zinc-500 mt-0.5">Colormap, value range, and opacity per heatmap — applied to the grid and the sample view.</p>
            </div>
            {heatmaps.map(f => (
                <HeatmapFieldRow key={f.name} datasetId={datasetId} field={f} readOnly={readOnly} onSaved={onSaved} />
            ))}
        </div>
    );
}

// Per-mask-overlay-field opacity (RGB/index masks like semantic_mask), edited in the
// "Visualization" tab. Masks have no colormap/range — just opacity. Saves per
// dataset-field via the same overlay_config store as heatmaps; applied to the
// grid composite and the sample-view canvas.
function MaskFieldRow({ datasetId, field, readOnly, onSaved }: {
    datasetId: number; field: SchemaField; readOnly?: boolean; onSaved: () => void;
}) {
    const cfg = field.config || {};
    const [opacity, setOpacity] = useState<number>(cfg.opacity ?? 0.6);
    const [saving, setSaving] = useState(false);
    const [saved, setSaved] = useState(false);

    const save = async () => {
        setSaving(true);
        try {
            await saveOverlayConfig(datasetId, field.name, { opacity });
            onSaved();
            setSaved(true);
            setTimeout(() => setSaved(false), 1500);
        } finally {
            setSaving(false);
        }
    };

    return (
        <div className="p-3 bg-zinc-800/40 border border-zinc-700 rounded-lg space-y-2">
            <div className="text-sm font-medium text-zinc-200">{field.name}</div>
            <div className="grid grid-cols-[5rem_1fr] gap-x-3 gap-y-2 items-center text-xs">
                <label className="text-zinc-400">Opacity</label>
                <div className="flex items-center gap-2">
                    <input type="range" min={0} max={1} step={0.05} value={opacity} disabled={readOnly}
                        onChange={e => setOpacity(Number(e.target.value))} className="flex-1 max-w-[220px]" />
                    <span className="text-zinc-500 w-9 text-right">{opacity.toFixed(2)}</span>
                </div>
            </div>
            <div className="flex justify-end">
                <button onClick={save} disabled={saving || readOnly} title={readOnly ? needsLevel('edit') : undefined}
                    className="px-3 py-1 text-xs bg-cyan-700 hover:bg-cyan-600 text-white rounded disabled:opacity-50">
                    {saving ? 'Saving…' : saved ? 'Saved ✓' : 'Save'}
                </button>
            </div>
        </div>
    );
}

function MaskOverlayConfig({ datasetId, schema, readOnly, onSaved }: {
    datasetId: number; schema: SchemaField[]; readOnly?: boolean; onSaved: () => void;
}) {
    // Class-probability fields and masks lists take an opacity too (ClassProbabilityRenderer, MasksRenderer).
    const masks = schema.filter(f => f.type === 'segmentation' || f.type === 'masks' || f.type === 'class_probabilities');
    if (masks.length === 0) return null;
    return (
        <div className="space-y-3">
            <div>
                <h3 className="text-sm font-semibold text-zinc-200">Mask Overlays</h3>
                <p className="text-xs text-zinc-500 mt-0.5">Opacity per segmentation mask — applied to the grid and the sample view.</p>
            </div>
            {masks.map(f => (
                <MaskFieldRow key={f.name} datasetId={datasetId} field={f} readOnly={readOnly} onSaved={onSaved} />
            ))}
        </div>
    );
}

// Shape of a dataset version row as returned by /datasets/{id}/versions.
interface DatasetVersion {
    id: number;
    name: string;
    description?: string | null;
    sample_count: number;
    created_at: string;
    // Who made it; null when unknown (a version made before versions recorded it, or history brought in
    // without an author).
    created_by?: string | null;
    // Who brought it in, when its date or author was stated by the request that made it; null otherwise.
    imported_by?: string | null;
    include_metadata?: boolean;
}

// The view changes in words and, for a tooltip, by name; null when there are none to report.
function describeViewChanges(changes: ViewChanges | null | undefined): { text: string; names: string } | null {
    if (!changes) return null;
    const kinds: [string[], string, string][] = [
        [changes.added, 'new saved view', 'new saved views'],
        [changes.removed, 'saved view removed', 'saved views removed'],
        [changes.filters_changed, 'saved view with changed filters', 'saved views with changed filters'],
    ];
    const changed = kinds.filter(([names]) => names.length > 0);
    if (changed.length === 0) return null;
    return {
        text: changed.map(([names, one, many]) => `${names.length} ${names.length === 1 ? one : many}`).join(', '),
        names: changed.map(([names, one]) => `${one}: ${names.join(', ')}`).join('\n'),
    };
}

function VersionsPanel({ datasetId, mirror, level, onViewSamples }: { datasetId: number; mirror?: DatasetMirror | null; level?: AccessLevel | null; onViewSamples?: (token: string, total: number, label: string) => void }) {
    // What the server allows: anyone with the dataset browses and compares versions, edit makes them and reverts to
    // one, manage deletes one (it can't be undone). What the user's level can't do is disabled here and says why.
    const editRefusal = refusal(level, 'edit');
    const manageRefusal = refusal(level, 'manage');
    const queryClient = useQueryClient();
    const [newName, setNewName] = useState('');
    const [newDesc, setNewDesc] = useState('');
    const [includeMetadata, setIncludeMetadata] = useState(true);
    const [creating, setCreating] = useState(false);
    // A revert puts the dataset back to exactly the version unless this is turned off.
    const [exactMembership, setExactMembership] = useState(true);
    const [restoreSettings, setRestoreSettings] = useState(false);
    // The version whose revert is being counted, before its question is asked.
    const [countingRevert, setCountingRevert] = useState<number | null>(null);
    // What the last revert says it did not put back.
    const [revertNote, setRevertNote] = useState<string | null>(null);
    const [diffPair, setDiffPair] = useState<[number, number] | null>(null);
    const [diffVsCurrent, setDiffVsCurrent] = useState<number | null>(null);

    const { data: versions, isLoading } = useQuery({
        queryKey: ['versions', datasetId],
        queryFn: async () => {
            const res = await fetch(`${API_BASE}/datasets/${datasetId}/versions`);
            return res.json();
        },
    });

    const { data: versionStatus } = useQuery({
        queryKey: ['version-status', datasetId],
        queryFn: async () => {
            const res = await fetch(`${API_BASE}/datasets/${datasetId}/versions/status`);
            return res.json();
        },
    });

    const { data: diffData } = useQuery({
        queryKey: ['version-diff', datasetId, diffPair, diffVsCurrent],
        queryFn: async () => {
            if (diffPair) {
                const res = await fetch(`${API_BASE}/datasets/${datasetId}/versions/diff/${diffPair[0]}/${diffPair[1]}`);
                return res.json();
            }
            if (diffVsCurrent !== null) {
                const res = await fetch(`${API_BASE}/datasets/${datasetId}/versions/current-diff/${diffVsCurrent}`);
                return res.json();
            }
            return null;
        },
        enabled: diffPair !== null || diffVsCurrent !== null,
    });

    const [createError, setCreateError] = useState<string | null>(null);

    const handleCreate = async () => {
        if (!newName.trim()) return;
        setCreating(true);
        setCreateError(null);
        try {
            const resp = await fetch(`${API_BASE}/datasets/${datasetId}/versions`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                credentials: 'include',
                body: JSON.stringify({ name: newName.trim(), description: newDesc.trim() || null, include_metadata: includeMetadata }),
            });
            if (!resp.ok) {
                const err = await resp.json().catch(() => ({ detail: resp.statusText }));
                noticeLevelRefusal(resp.status, err.detail);
                setCreateError(err.detail || 'Failed to create version');
                return;
            }
            setNewName('');
            setNewDesc('');
            queryClient.invalidateQueries({ queryKey: ['versions', datasetId] });
        } catch (e: unknown) {
            setCreateError((e instanceof Error && e.message) || 'Network error');
        } finally {
            setCreating(false);
        }
    };

    // Counts what the revert would change, asks with those numbers, then reverts. Without the numbers it doesn't ask.
    const handleRevert = async (v: DatasetVersion) => {
        setCountingRevert(v.id);
        let question: string;
        try {
            const [diffRes, datasetRes] = await Promise.all([
                // Asked again after a network error (readAgain, lib/api.ts).
                readAgain('version-current-diff', `${API_BASE}/datasets/${datasetId}/versions/current-diff/${v.id}`, { credentials: 'include' }),
                readAgain('dataset', `${API_BASE}/datasets/${datasetId}`, { credentials: 'include' }),
            ]);
            const failed = [diffRes, datasetRes].find(res => !res.ok);
            if (failed) {
                const err = await failed.json().catch(() => ({}));
                throw new Error(err.detail || `status ${failed.status}`);
            }
            const defaultView: string | null = (await datasetRes.json()).default_view?.name ?? null;
            question = revertQuestion(v, await diffRes.json(), exactMembership, restoreSettings, defaultView);
        } catch (e: unknown) {
            alert(`Could not count what this revert would change, so nothing was reverted: ${e instanceof Error ? e.message : e}`);
            return;
        } finally {
            setCountingRevert(null);
        }
        if (!confirm(question)) return;
        setRevertNote(null);
        const res = await fetch(`${API_BASE}/datasets/${datasetId}/versions/${v.id}/revert?exact_membership=${exactMembership}&restore_settings=${restoreSettings}`, {
            method: 'POST', credentials: 'include',
        });
        if (res.ok) {
            // The counts are asked again by notifySamplesMutated (SAMPLE_COUNT_KEY).
            queryClient.invalidateQueries({ predicate: query => query.queryKey[0] !== SAMPLE_COUNT_KEY });
            // invalidateQueries can't reach the grid's manual
            // page cache — signal it so reverted rows show.
            notifySamplesMutated(datasetId);
            // A recorded layouts setting that could not be put back: a note, not a failure.
            const answer: { map_dims_kept?: string; warnings?: string[] } = await res.json();
            if (answer.map_dims_kept) setRevertNote((answer.warnings ?? []).join(' '));
        } else {
            const err = await res.json().catch(() => ({}));
            noticeLevelRefusal(res.status, err.detail);
            alert(err.detail || 'Revert failed');
        }
    };

    const handleDelete = async (versionId: number) => {
        try {
            const res = await fetch(`${API_BASE}/datasets/${datasetId}/versions/${versionId}`, {
                method: 'DELETE', credentials: 'include',
            });
            if (!res.ok) {
                const err = await res.json().catch(() => ({}));
                noticeLevelRefusal(res.status, err.detail);
                throw new Error(err.detail || `status ${res.status}`);
            }
        } catch (e: unknown) {
            alert(`The version was not deleted: ${e instanceof Error ? e.message : e}`);
            return;
        }
        queryClient.invalidateQueries({ queryKey: ['versions', datasetId] });
        if (diffVsCurrent === versionId) setDiffVsCurrent(null);
    };

    const statusViewChanges = describeViewChanges(versionStatus?.view_changes);
    const diffViewChanges = describeViewChanges(diffData?.view_changes);

    const primaryVersions = mirror?.primary_versions ?? 0;

    return (
        <div className="space-y-4">
            {mirror && primaryVersions > 0 && (
                <p data-testid="primary-versions-note" className="text-xs text-zinc-400 bg-zinc-800/50 rounded border border-zinc-800 p-2">
                    {primaryHost(mirror)} keeps {primaryVersions === 1 ? '1 version' : `${primaryVersions.toLocaleString()} versions`} of
                    this dataset, and {primaryVersions === 1 ? 'it stays' : 'they stay'} there: a mirror follows the dataset as
                    it is now, not its history. Versions listed here are ones made on this server.
                </p>
            )}
            {/* Current status */}
            {versionStatus && (
                <div className={`border rounded-lg p-3 ${
                    versionStatus.current_version
                        ? 'border-green-800/50 bg-green-900/10'
                        : versionStatus.has_changes
                            ? 'border-yellow-800/50 bg-yellow-900/10'
                            : 'border-zinc-800'
                }`}>
                    <div className="text-sm">
                        {versionStatus.current_version ? (
                            <span className="text-green-400">
                                Current state matches <strong>{versionStatus.current_version.name}</strong>
                            </span>
                        ) : versionStatus.has_changes ? (
                            <span className="text-yellow-400">
                                Unsaved changes {versionStatus.latest_version && <>since <strong>{versionStatus.latest_version.name}</strong></>}
                            </span>
                        ) : (
                            <span className="text-zinc-400">No versions yet</span>
                        )}
                    </div>
                    {statusViewChanges && (
                        <p className="text-xs text-yellow-300/80 mt-1" title={statusViewChanges.names} data-testid="status-view-changes">
                            {statusViewChanges.text}
                        </p>
                    )}
                </div>
            )}

            {revertNote && (
                <p role="status" data-testid="version-revert-note" className="text-xs text-amber-300 bg-amber-900/20 rounded border border-amber-800/50 p-2">
                    {revertNote}
                </p>
            )}

            {/* Create new version */}
            <fieldset disabled={!!editRefusal} title={editRefusal} className="min-w-0 border border-zinc-800 rounded-lg p-3 space-y-2 disabled:opacity-60">
                {/* The fieldset's name; floated, it sits inside the box as the heading did, not on its border. */}
                <legend className="float-left w-full text-sm font-medium text-zinc-200">Create Version</legend>
                <input
                    type="text"
                    value={newName}
                    onChange={(e) => setNewName(e.target.value)}
                    placeholder="Version name (e.g., v2.0)"
                    className="w-full bg-zinc-800 border border-zinc-700 rounded px-3 py-1.5 text-sm text-white focus:outline-none focus:ring-1 focus:ring-cyan-500"
                    onKeyDown={(e) => e.key === 'Enter' && handleCreate()}
                />
                <input
                    type="text"
                    value={newDesc}
                    onChange={(e) => setNewDesc(e.target.value)}
                    placeholder="Description (optional)"
                    className="w-full bg-zinc-800 border border-zinc-700 rounded px-3 py-1.5 text-sm text-white focus:outline-none focus:ring-1 focus:ring-cyan-500"
                />
                <div className="space-y-2">
                    <div className="text-xs font-medium text-zinc-400">Snapshot Mode</div>
                    <div className="space-y-1.5">
                        <label className="flex items-start gap-2 cursor-pointer p-2 rounded border transition-colors ${includeMetadata ? 'border-green-500/30 bg-green-500/5' : 'border-zinc-800 hover:border-zinc-700'}">
                            <input
                                type="radio"
                                checked={includeMetadata}
                                onChange={() => setIncludeMetadata(true)}
                                className="accent-cyan-500 mt-0.5"
                            />
                            <div>
                                <div className="text-sm text-zinc-200">Full snapshot</div>
                                <div className="text-xs text-zinc-500">Preserves sample data and dataset display settings for historical browsing. Storage scales with metadata size.</div>
                            </div>
                        </label>
                        <label className="flex items-start gap-2 cursor-pointer p-2 rounded border transition-colors ${!includeMetadata ? 'border-yellow-500/30 bg-yellow-500/5' : 'border-zinc-800 hover:border-zinc-700'}">
                            <input
                                type="radio"
                                checked={!includeMetadata}
                                onChange={() => setIncludeMetadata(false)}
                                className="accent-cyan-500 mt-0.5"
                            />
                            <div>
                                <div className="text-sm text-zinc-200">Hash-only (lightweight)</div>
                                <div className="text-xs text-zinc-500">Detects what changed but cannot restore old data. ~40 bytes per sample. Best for large datasets.</div>
                            </div>
                        </label>
                    </div>
                    {createError && (
                        <div className="text-xs text-red-400 bg-red-900/20 border border-red-800/50 rounded px-2 py-1">
                            {createError}
                        </div>
                    )}
                    <button
                        onClick={handleCreate}
                        disabled={!newName.trim() || creating}
                        className="w-full px-3 py-1.5 text-sm bg-cyan-500 text-white rounded hover:bg-cyan-600 disabled:opacity-50 transition-colors"
                    >
                        {creating ? 'Creating snapshot...' : 'Create Version'}
                    </button>
                </div>
            </fieldset>

            {/* Version list */}
            {isLoading && <div className="text-sm text-zinc-500">Loading versions...</div>}

            {versions && versions.length === 0 && (
                <div className="text-sm text-zinc-500 text-center py-4">
                    No versions yet. Create one to start tracking changes.
                </div>
            )}

            {/* What a revert does; a revert takes edit, so only who may revert chooses. */}
            {!!versions?.length && !editRefusal && <div className="space-y-1 text-xs text-zinc-400">
                <label className="flex items-center gap-2">
                    <input type="checkbox" checked={exactMembership} onChange={event => setExactMembership(event.target.checked)} />
                    A revert puts the dataset back to exactly the version: samples and public saved views added since are removed, deleted ones restored
                </label>
                <label className="flex items-center gap-2">
                    <input type="checkbox" checked={restoreSettings} onChange={event => setRestoreSettings(event.target.checked)} />
                    Also restore the dataset&apos;s settings: description, media fields, class names and colours, and the view it opens on
                </label>
            </div>}
            {versions && versions.map((v: DatasetVersion, idx: number) => (
                <div key={v.id} className={`border rounded-lg p-3 ${idx === 0 ? 'border-cyan-800/50 bg-cyan-900/5' : 'border-zinc-800'}`}>
                    <div className="flex items-center justify-between">
                        <div>
                            <div className="flex items-center gap-2">
                                <span className="text-sm font-medium text-zinc-200">{v.name}</span>
                                {idx === 0 && <span className="text-[10px] px-1.5 py-0.5 bg-cyan-500/20 text-cyan-400 border border-cyan-500/30 rounded">latest</span>}
                                <span className={`text-[10px] px-1.5 py-0.5 rounded border ${
                                    v.include_metadata !== false
                                        ? 'bg-green-500/10 text-green-400 border-green-500/30'
                                        : 'bg-zinc-800 text-zinc-500 border-zinc-700'
                                }`}>
                                    {v.include_metadata !== false ? 'Full snapshot' : 'Hash-only'}
                                </span>
                            </div>
                            {v.description && <div className="text-xs text-zinc-500 mt-0.5">{v.description}</div>}
                            <div className="text-xs text-zinc-600 mt-0.5">
                                {v.sample_count.toLocaleString()} samples • {new Date(v.created_at).toLocaleDateString()}
                                {' '}• {versionMaker(v)}
                            </div>
                        </div>
                        <div className="flex items-center gap-2">
                            <button
                                onClick={() => { setDiffVsCurrent(v.id); setDiffPair(null); }}
                                className={`text-xs px-2 py-1 rounded transition-colors ${
                                    diffVsCurrent === v.id
                                        ? 'bg-cyan-500/20 text-cyan-400 border border-cyan-500/50'
                                        : 'text-zinc-400 hover:text-cyan-400 border border-zinc-700 hover:border-cyan-500/50'
                                }`}
                            >
                                Diff vs Current
                            </button>
                            {v.include_metadata !== false && <Link href={`/datasets/${datasetId}/versions/${v.id}`} className="text-xs text-cyan-400 px-2 py-1">Browse snapshot</Link>}
                            {v.include_metadata !== false && versionStatus?.current_version?.id !== v.id && (
                                <button
                                    onClick={() => handleRevert(v)}
                                    disabled={!!editRefusal || countingRevert !== null}
                                    title={editRefusal}
                                    className="text-xs text-zinc-400 hover:text-amber-400 border border-zinc-700 hover:border-amber-500/50 px-2 py-1 rounded transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
                                >
                                    {countingRevert === v.id ? 'Counting…' : exactMembership ? 'Revert to this snapshot' : 'Restore sample data'}
                                </button>
                            )}
                            {versionStatus?.current_version?.id === v.id && (
                                <span className="text-xs text-green-400 px-2 py-1">current</span>
                            )}
                            <button
                                onClick={() => {
                                    // A deleted version cannot be restored; revert already asks first.
                                    if (!confirm(`Delete version "${v.name}"?\n\nThis cannot be undone.`)) return;
                                    handleDelete(v.id);
                                }}
                                disabled={!!manageRefusal}
                                title={manageRefusal}
                                className="text-xs text-zinc-600 hover:text-red-400 transition-colors disabled:opacity-50 disabled:cursor-not-allowed disabled:hover:text-zinc-600"
                            >
                                Delete
                            </button>
                        </div>
                    </div>
                </div>
            ))}

            {/* Diff results */}
            {diffData && (
                <div className="border border-cyan-800/50 bg-cyan-900/10 rounded-lg p-3 space-y-2">
                    <div className="text-sm font-medium text-cyan-400">
                        {diffData.vs === 'current' ? 'Changes since this version' : `Diff: v${diffData.version_a} → v${diffData.version_b}`}
                    </div>
                    {diffData.dataset_changed === true && <p className="text-xs text-amber-300">Dataset schema or display settings also changed.</p>}
                    {diffViewChanges && (
                        <p className="text-xs text-amber-300" title={diffViewChanges.names} data-testid="diff-view-changes">
                            Saved views also changed: {diffViewChanges.text}.
                        </p>
                    )}
                    <div className="grid grid-cols-2 gap-2 text-sm">
                        {[
                            { type: 'added', color: 'green', count: diffData.added || 0 },
                            { type: 'removed', color: 'red', count: diffData.removed || 0 },
                            { type: 'modified', color: 'yellow', count: diffData.modified || 0 },
                            { type: 'unchanged', color: 'zinc', count: diffData.unchanged || 0 },
                        ].map(({ type, color, count }) => (
                            <button
                                key={type}
                                disabled={count === 0 || !onViewSamples || type === 'unchanged'}
                                onClick={async () => {
                                    if (!onViewSamples || count === 0) return;
                                    const versionId = diffVsCurrent || diffPair?.[0];
                                    if (!versionId) return;
                                    if (diffPair || type !== 'added') {
                                        const viewedVersion = diffPair && type === 'added' ? diffPair[1] : versionId;
                                        const params = new URLSearchParams({ change_type: type, diff_base: String(versionId) });
                                        if (diffPair) params.set('diff_target', String(diffPair[1]));
                                        // eslint-disable-next-line @next/next/no-location-assign-relative-destination -- Open the snapshot in a fresh document so live dataset panel state cannot carry over.
                                        window.location.assign(`/datasets/${datasetId}/versions/${viewedVersion}?${params}`);
                                        return;
                                    }
                                    const url = diffData.vs === 'current'
                                        ? `${API_BASE}/datasets/${datasetId}/versions/current-diff/${versionId}/select?change_type=${type}`
                                        : `${API_BASE}/datasets/${datasetId}/versions/diff/${diffPair![0]}/${diffPair![1]}/select?change_type=${type}`;
                                    // Materialize the FULL change set server-side into a selection
                                    // token; the grid scopes via in_selection — no id list is paged
                                    // to or held by the client (gate-pass V5 paged ALL ids).
                                    try {
                                        const res = await fetch(url, { method: 'POST' });
                                        if (!res.ok) {
                                            if (res.status === 401) window.dispatchEvent(new Event('fridge:unauthorized'));
                                            throw new Error(`HTTP ${res.status}`);
                                        }
                                        const data = await res.json();
                                        if (data.token) onViewSamples(data.token, data.total ?? count, `${type} (${count.toLocaleString()})`);
                                    } catch (e) {
                                        alert(`Couldn't open these samples: ${(e as Error).message}`);
                                    }
                                }}
                                className={`flex items-center gap-2 text-left ${count > 0 && onViewSamples && type !== 'unchanged' ? 'cursor-pointer hover:underline' : ''}`}
                            >
                                <span className={`w-2 h-2 rounded-full bg-${color}-500`}></span>
                                <span className={`text-${color}-400`}>{count.toLocaleString()} {type}</span>
                            </button>
                        ))}
                    </div>
                    {onViewSamples && <div className="text-xs text-zinc-600">Click a count to view those samples</div>}
                </div>
            )}

            <div className="text-xs text-zinc-500">
                Versions capture a snapshot of all sample metadata. Compare versions to see what changed.
            </div>
        </div>
    );
}

// Dataset Settings → Embeddings map layouts (lib/map-layouts.ts): the setting, sent at once and alone at manage level,
// and the maps whose next fit removes a layout under it. Those are read from the dataset asked anew each time the
// dialog opens: a fit made since the page last asked has removed what its cached answer still names.
function MapLayoutsSetting({ dataset, manageRefusal }: { dataset: Dataset; manageRefusal?: string }) {
    const queryClient = useQueryClient();
    const change = useChangeMapDims(dataset.id);
    const [openedAt] = useState(() => Date.now());
    const asked = useQuery({ queryKey: ['dataset', dataset.id], queryFn: () => getDataset(dataset.id), refetchOnWindowFocus: false });
    useEffect(() => {
        void queryClient.invalidateQueries({ queryKey: ['dataset', dataset.id] });
    }, [queryClient, dataset.id]);
    const removes = asked.dataUpdatedAt >= openedAt ? willRemoveWords(dataset.will_remove) : null;
    const reason = dataset.mirror ? MAP_DIMS_MIRROR : manageRefusal;
    const id = useId();
    // A choice that is being sent is disabled, and a disabled control loses the focus: with the keyboard (an arrow
    // key chooses at once) the focus would be gone from the group. It goes back to the stored choice once answered.
    const group = useRef<HTMLElement>(null);
    const focusAfter = useRef(false);
    const choose = (dims: MapDims) => {
        focusAfter.current = !!group.current?.contains(document.activeElement);
        change.mutate(dims);
    };
    useEffect(() => {
        if (change.isPending || !focusAfter.current) return;
        focusAfter.current = false;
        group.current?.querySelector<HTMLInputElement>('input[type="radio"]:checked')?.focus();
    }, [change.isPending, dataset.map_dims]);
    return (
        <section ref={group} data-testid="dataset-map-dims" aria-labelledby={`${id}-heading`} className="space-y-2 border-t border-zinc-800 pt-4">
            <h3 id={`${id}-heading`} className="text-sm font-semibold text-zinc-200">{MAP_DIMS_GROUP}</h3>
            {!reason && <p className="text-xs text-zinc-400">{MAP_DIMS_SAVED_AT_ONCE}</p>}
            {(Object.keys(MAP_DIMS_NAMES) as MapDims[]).map(dims => (
                <div key={dims}>
                    <label className="inline-flex items-center gap-2 text-sm text-zinc-200">
                        <input type="radio" name={id} checked={dataset.map_dims === dims} aria-describedby={`${id}-${dims}`}
                            disabled={!!reason || change.isPending} title={reason} onChange={() => choose(dims)}
                            className="accent-cyan-500 disabled:opacity-50" />
                        {MAP_DIMS_NAMES[dims]}
                    </label>
                    <p id={`${id}-${dims}`} data-testid={`map-dims-does-${dims}`} className="text-xs text-zinc-500 ml-6">{choiceSentence(dims)}</p>
                </div>
            ))}
            {reason && <p className="text-xs text-zinc-400">{reason}</p>}
            {change.isPending && <p role="status" data-testid="map-dims-changing" className="text-xs text-cyan-300">{MAP_DIMS_CHANGING}</p>}
            {change.error && <p role="alert" data-testid="map-dims-error" className="text-xs text-red-400">{change.error.message}</p>}
            {asked.error && <p role="alert" className="text-xs text-red-400">{MAP_DIMS_UNREAD} {asked.error.message}</p>}
            {removes && (
                <div data-testid="map-dims-will-remove" className="text-xs text-amber-300">
                    {removes.maps.map(words => <p key={words}>{words}</p>)}
                    <p>{removes.note}</p>
                </div>
            )}
        </section>
    );
}

// Asked before a manager lowers or removes their own manage share (DatasetShares).
function lowerOwnShare(level: AccessLevel): string {
    return `Lower your own access to this dataset from Manage to ${levelLabel(level)}?\n\n`
        + 'Unless one of your groups gives you Manage, you will no longer be able to change who has access, delete '
        + "versions or delete the dataset, and you can't give yourself Manage again.";
}
const REMOVE_OWN_SHARE = 'Remove your own share of this dataset?\n\n'
    + 'Unless one of your groups or the everyone level gives you access, you will no longer be able to open it. Even '
    + "then, unless a group gives you Manage, you will no longer be able to change who has access, and you can't give "
    + 'yourself Manage again.';

// Dataset Settings → Access, for a manager: the users and groups the dataset is shared with, each at a level that can
// be changed or removed, and a picker to share it with another user or group. Each change is sent at once. A change's
// error goes to `onError`, which the Access section shows: a refusal for the level re-reads the dataset, which can
// replace this list with the user's own level, and the server's words must stay.
// Dataset Settings → Access: whether the assistant may read the dataset (assistant_closed, docs/ASSISTANT.md). Sent at
// once, at manage level; below it, the level's reason. This server's own, on a mirror too.
function AssistantAccess({ dataset, manageRefusal }: { dataset: Dataset; manageRefusal?: string }) {
    const queryClient = useQueryClient();
    const [closed, setClosed] = useState(!!dataset.assistant_closed);
    const save = useMutation({
        mutationFn: (next: boolean) => updateDataset(dataset.id, { assistant_closed: next }),
        onSuccess: updated => {
            setClosed(!!updated.assistant_closed);
            // PATCH answers no sidebar_expand_all or access_level: keep the cached ones.
            queryClient.setQueryData<Dataset>(['dataset', dataset.id], old => old && {
                ...old, assistant_closed: updated.assistant_closed,
            });
            queryClient.invalidateQueries({ queryKey: ['dataset', dataset.id] });
            queryClient.invalidateQueries({ queryKey: ['datasets'] });
        },
    });
    const noteId = useId();
    return (
        <div className="space-y-1">
            <label className="inline-flex items-center gap-3 text-sm text-zinc-200">
                <button type="button" role="switch" aria-checked={!closed} aria-label="The assistant may read this dataset"
                    aria-describedby={noteId} disabled={!!manageRefusal || save.isPending} title={manageRefusal}
                    onClick={() => save.mutate(!closed)}
                    className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors disabled:opacity-50 ${closed ? 'bg-zinc-700' : 'bg-cyan-600'}`}>
                    <span className={`inline-block h-5 w-5 rounded-full bg-white transition-transform ${closed ? 'translate-x-0.5' : 'translate-x-5'}`} />
                </button>
                The assistant may read this dataset
            </label>
            <p id={noteId} className="text-xs text-zinc-500">
                {manageRefusal
                    ?? (closed
                        ? 'Closed: the assistant leaves this dataset out for everyone, administrators too. People open it here as before.'
                        : 'Open: when an administrator lets them use the assistant (Settings → Assistant), it reads this dataset as the person using it.')}
            </p>
            {save.error && <p role="alert" className="text-xs text-red-400">{save.error.message}</p>}
        </div>
    );
}

function DatasetShares({ datasetId, onError }: { datasetId: number; onError: (message: string | null) => void }) {
    const queryClient = useQueryClient();
    const { user } = useUser();
    const [target, setTarget] = useState('');  // "user:<id>" or "group:<name>"
    const [newLevel, setNewLevel] = useState<AccessLevel>('edit');
    const access = useQuery({
        queryKey: ['dataset-access', datasetId],
        queryFn: () => getDatasetAccess(datasetId),
        retry: false,
        meta: { errorHandledLocally: true },
    });
    const candidates = useQuery({
        queryKey: ['dataset-access-candidates', datasetId],
        queryFn: () => getAccessCandidates(datasetId),
        retry: false,
        meta: { errorHandledLocally: true },
    });
    const changed = () => {
        queryClient.invalidateQueries({ queryKey: ['dataset-access', datasetId] });
        // The caller's own level may be one of those changed.
        queryClient.invalidateQueries({ queryKey: ['dataset', datasetId] });
    };
    const grant = useMutation({
        mutationFn: ({ to, level }: { to: { user_id: number } | { group: string }; level: AccessLevel }) => grantDatasetAccess(datasetId, to, level),
        onMutate: () => onError(null),
        onSuccess: () => { setTarget(''); changed(); },
        onError: failure => onError(failure.message),
    });
    const revoke = useMutation({
        mutationFn: (from: { user_id: number } | { group_id: number }) => revokeDatasetAccess(datasetId, from),
        onMutate: () => onError(null),
        onSuccess: changed,
        onError: failure => onError(failure.message),
    });
    const loadError = access.error ?? candidates.error;
    const busy = grant.isPending || revoke.isPending;
    const shared = access.data;
    // Whoever has a share already is changed in the list, not added again.
    const users = (candidates.data?.users ?? []).filter(user => !shared?.grants.some(grantee => grantee.user_id === user.id));
    const groups = (candidates.data?.groups ?? []).filter(group => !shared?.group_grants.some(grantee => grantee.group_id === group.id));
    const share = () => {
        const [kind, value] = [target.slice(0, target.indexOf(':')), target.slice(target.indexOf(':') + 1)];
        if (!value) return;
        grant.mutate({ to: kind === 'user' ? { user_id: Number(value) } : { group: value }, level: newLevel });
    };
    const levelSelect = (label: string, value: AccessLevel, onChange: (level: AccessLevel) => void) => (
        <select aria-label={label} value={value} disabled={busy} onChange={event => onChange(event.target.value as AccessLevel)}
            className="bg-zinc-800 border border-zinc-700 rounded px-2 py-1 text-sm text-zinc-200 disabled:opacity-50">
            {LEVELS.map(level => <option key={level} value={level}>{levelLabel(level)}</option>)}
        </select>
    );
    // `ownManage`: the row is the caller's own manage share. Lowering or removing it can take away the Access section, or
    // the dataset, so it is asked first. Whether one of their groups gives them manage too isn't known here (the client
    // sees the groups' shares, not their members), so it asks whenever their own row gives manage. An administrator
    // keeps manage everywhere and is never asked.
    const row = (key: string, name: ReactNode, label: string, level: AccessLevel, to: { user_id: number } | { group: string }, from: { user_id: number } | { group_id: number }, ownManage = false) => (
        <li key={key} className="flex items-center gap-2 py-1.5">
            <span className="flex-1 min-w-0 truncate text-sm text-zinc-200">{name}</span>
            {levelSelect(`Level for ${label}`, level, next => {
                if (ownManage && next !== 'manage' && !confirm(lowerOwnShare(next))) return;
                grant.mutate({ to, level: next });
            })}
            <button type="button" aria-label={`Remove ${label}`} title={`Remove ${label}'s access`} disabled={busy}
                onClick={() => {
                    if (ownManage && !confirm(REMOVE_OWN_SHARE)) return;
                    revoke.mutate(from);
                }}
                className="px-2 py-1 text-xs text-zinc-400 hover:text-red-400 border border-zinc-700 rounded disabled:opacity-50">
                Remove
            </button>
        </li>
    );
    return (
        <div className="space-y-2">
            <h4 className="text-sm font-medium text-zinc-400">Shared with</h4>
            <p className="text-xs text-zinc-500">Changes here apply at once. Each person has the highest of their own level, their groups&apos; and the everyone level.</p>
            {!shared && !access.isError && <p className="text-sm text-zinc-500">Loading…</p>}
            {shared && (shared.grants.length || shared.group_grants.length ? (
                <ul aria-label="Shared with" className="divide-y divide-zinc-800">
                    {shared.group_grants.map(grantee => row(
                        `group:${grantee.group_id}`,
                        <><span className="mr-1 text-[10px] uppercase text-zinc-500 border border-zinc-700 rounded px-1">Group</span> {grantee.name}</>,
                        `group ${grantee.name}`, grantee.level, { group: grantee.name }, { group_id: grantee.group_id },
                    ))}
                    {shared.grants.map(grantee => row(
                        `user:${grantee.user_id}`,
                        <>
                            {grantee.username}
                            {grantee.email && <> <span className="text-zinc-500">({grantee.email})</span></>}
                            {grantee.role === 'guest' && <> <span className="ml-1 text-xs text-zinc-500">guest: View at most</span></>}
                            {grantee.role === 'admin' && <> <span className="ml-1 text-xs text-zinc-500">administrator: Manage everywhere</span></>}
                        </>,
                        grantee.username, grantee.level, { user_id: grantee.user_id }, { user_id: grantee.user_id },
                        user?.role !== 'admin' && grantee.user_id === user?.id && grantee.level === 'manage',
                    ))}
                </ul>
            ) : <p className="text-sm text-zinc-500">Not shared with any user or group.</p>)}
            <div className="flex items-center gap-2 pt-1">
                <select aria-label="User or group to share with" value={target} disabled={busy || !candidates.data} onChange={event => setTarget(event.target.value)}
                    className="flex-1 min-w-0 bg-zinc-800 border border-zinc-700 rounded px-2 py-1 text-sm text-zinc-200 disabled:opacity-50">
                    <option value="">Add a user or group…</option>
                    {groups.length > 0 && <optgroup label="Groups">
                        {groups.map(group => <option key={group.id} value={`group:${group.name}`}>{group.name}</option>)}
                    </optgroup>}
                    {users.length > 0 && <optgroup label="Users">
                        {users.map(user => <option key={user.id} value={`user:${user.id}`}>{user.username}</option>)}
                    </optgroup>}
                </select>
                {levelSelect('Level for the new share', newLevel, setNewLevel)}
                <button type="button" onClick={share} disabled={busy || !target}
                    className="px-3 py-1 text-sm bg-zinc-800 hover:bg-zinc-700 text-white rounded border border-zinc-700 disabled:opacity-50">
                    Share
                </button>
            </div>
            {loadError && <p role="alert" className="text-xs text-red-400">{loadError.message}</p>}
        </div>
    );
}

interface Props {
    dataset: Dataset;
    onClose: () => void;
    onViewSamples?: (token: string, total: number, label: string) => void;
}

const DECLARED_TYPES: DeclaredFieldType[] = ['unknown', 'boolean', 'number', 'string', 'datetime', 'list', 'object'];
const REBUILDING_NOTE = 'Its index is being rebuilt in the background (Jobs shows its progress). Until then it filters and sorts correctly, only slower.';

// What a field means, under its name in the Fields tab: its description and unit, saved together with their own
// Save. A default description (the server's own, for the built-in fields only) fills the text area and
// is marked as such until someone saves their own; saving an empty one brings the default back.
const DEFAULT_DESCRIPTION_NOTE = 'Default description: nobody has written one for this field yet.';
// The server's refusal of a change to a field the primary owns, on a mirror (guard_mirror_fields): the reason its
// description and unit are disabled there. The mirror's own `@local.` fields are described here.
const MIRROR_REFUSAL = 'This dataset is a read-only mirror of a dataset on another Freedom Ridge instance: change it there';

function FieldDescriptionEditor({ datasetId, field, readOnly, mirrored, onSaved }: {
    datasetId: number; field: SchemaField; readOnly: boolean; mirrored: boolean; onSaved: () => Promise<void>;
}) {
    const [description, setDescription] = useState(field.description ?? '');
    const [unit, setUnit] = useState(field.unit ?? '');
    const [saving, setSaving] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const noteId = useId();
    const isDefault = field.description_source === 'default';
    // Only what was changed is sent: a default left as it is stays the default.
    const changes = {
        ...(description !== (field.description ?? '') ? { description } : {}),
        ...(unit !== (field.unit ?? '') ? { unit } : {}),
    };
    // Below edit, the level says why (as the server checks it first); on a mirror, a field of the primary's.
    const reason = readOnly ? needsLevel('edit') : mirrored && field.origin !== 'local' ? MIRROR_REFUSAL : undefined;
    const locked = reason !== undefined;

    const save = async () => {
        setSaving(true);
        setError(null);
        try {
            await setFieldDescription(datasetId, field.name, changes);
            await onSaved();
        } catch (failure) {
            setError(failure instanceof Error ? failure.message : 'Could not save the description');
        } finally {
            setSaving(false);
        }
    };

    return (
        <div className="space-y-1.5">
            <textarea aria-label={`Description of ${field.name}`} value={description} rows={2} maxLength={1000}
                disabled={locked || saving} title={reason}
                aria-describedby={isDefault && !locked ? noteId : undefined}
                placeholder="What this field means"
                onChange={event => { setDescription(event.target.value); setError(null); }}
                className={`w-full bg-zinc-800 border border-zinc-700 rounded px-2 py-1 text-sm disabled:opacity-50 ${isDefault && !('description' in changes) ? 'italic text-zinc-400' : 'text-zinc-200'}`} />
            {isDefault && <p id={noteId} className="text-xs text-zinc-500">{DEFAULT_DESCRIPTION_NOTE}</p>}
            <div className="flex items-center gap-3">
                <input aria-label={`Unit of ${field.name}`} value={unit} maxLength={40} disabled={locked || saving}
                    title={reason} placeholder="Unit"
                    onChange={event => { setUnit(event.target.value); setError(null); }}
                    className="w-32 bg-zinc-800 border border-zinc-700 rounded px-2 py-1 text-sm text-zinc-200 disabled:opacity-50" />
                <button aria-label={`Save description and unit of ${field.name}`} onClick={save}
                    disabled={locked || saving || Object.keys(changes).length === 0} title={reason}
                    className="ml-auto px-3 py-1 text-sm bg-cyan-700 hover:bg-cyan-600 rounded text-white disabled:opacity-40">
                    {saving ? 'Saving…' : 'Save description'}
                </button>
            </div>
            {error && <p role="alert" className="text-xs text-red-400">{error}</p>}
        </div>
    );
}

// Whether the assistant gets a field's values (values_private, docs/ASSISTANT.md): sent at once, at edit level. This
// server's own, on a mirror too, so it is offered for every field there.
function FieldPrivacyToggle({ datasetId, field, readOnly, onSaved }: {
    datasetId: number; field: SchemaField; readOnly: boolean; onSaved: () => Promise<void>;
}) {
    const [saving, setSaving] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const reason = readOnly ? needsLevel('edit') : undefined;
    const toggle = async (values_private: boolean) => {
        setSaving(true);
        setError(null);
        try {
            await setFieldDescription(datasetId, field.name, { values_private });
            await onSaved();
        } catch (failure) {
            setError(failure instanceof Error ? failure.message : "Could not change whether the assistant gets this field's values");
        } finally {
            setSaving(false);
        }
    };
    return (
        <div>
            <label className="inline-flex items-center gap-2 text-sm text-zinc-300">
                {/* The reason on the control itself, as the description and unit boxes carry theirs: a title, which is
                    also its accessible description (its name is the label's words). */}
                <input type="checkbox" checked={!!field.values_private} disabled={readOnly || saving} title={reason}
                    onChange={event => toggle(event.target.checked)}
                    className="rounded bg-zinc-800 border-zinc-700 text-cyan-600 focus:ring-cyan-500 disabled:opacity-50" />
                Keep this field&apos;s values from the assistant
            </label>
            {error && <p role="alert" className="text-xs text-red-400">{error}</p>}
        </div>
    );
}

// A field in the Fields tab: its declared type (metadata fields only) and what it means.
function FieldTypeRow({ datasetId, field, readOnly, mirrored, onSaved }: {
    datasetId: number; field: SchemaField; readOnly: boolean; mirrored: boolean; onSaved: () => Promise<void>;
}) {
    const [fieldType, setType] = useState<DeclaredFieldType>(field.declared_type || 'unknown');
    const [saving, setSaving] = useState(false);
    const [error, setError] = useState<string | null>(null);
    // A change with many values to convert runs as a job: the type it goes to while it runs. When it ends the schema
    // is read again, and the row shows the new type.
    const [converting, setConverting] = useState<DeclaredFieldType | null>(null);
    const disabled = readOnly || saving || field.is_promoted;
    const typed = field.origin === 'metadata' && !!field.declared_type;

    const save = async () => {
        setSaving(true);
        setError(null);
        try {
            await setFieldType(datasetId, field.name, fieldType, () => setConverting(fieldType));
            await onSaved();
        } catch (failure) {
            // A refusal says how many stored values neither fit the new type nor convert to it, and one sample.
            setError(failure instanceof Error ? failure.message : 'Could not change the field type');
        } finally {
            setSaving(false);
            setConverting(null);
        }
    };

    return (
        <div role="group" aria-label={field.name} className="border border-zinc-800 rounded-lg p-3 space-y-2">
            <div className="flex items-center gap-3">
                <span className="flex-1 text-sm font-mono text-zinc-200 truncate" title={field.name}>{field.name}</span>
                {typed && <>
                    <select aria-label={`Declared type for ${field.name}`} value={fieldType} disabled={disabled}
                        title={readOnly ? needsLevel('edit') : undefined}
                        onChange={event => { setType(event.target.value as DeclaredFieldType); setError(null); }}
                        className="bg-zinc-800 border border-zinc-700 rounded px-2 py-1 text-sm text-zinc-200 disabled:opacity-50">
                        {DECLARED_TYPES.map(type => <option key={type} value={type}>{type}</option>)}
                    </select>
                    <button aria-label={`Save type for ${field.name}`} onClick={save}
                        disabled={disabled || fieldType === field.declared_type}
                        title={readOnly ? needsLevel('edit') : undefined}
                        className="px-3 py-1 text-sm bg-cyan-700 hover:bg-cyan-600 rounded text-white disabled:opacity-40">
                        {converting ? 'Converting…' : saving ? 'Saving…' : 'Save'}
                    </button>
                </>}
            </div>
            {typed && field.is_promoted && <p className="text-xs text-zinc-500">Remove this field&apos;s index in the Indexes tab before changing its type.</p>}
            {converting && <p role="status" className="text-xs text-cyan-300">
                Changing to {converting}: its values are being converted (a job, in Jobs). The field takes no other write
                until it ends, and shows its new type then.
            </p>}
            {error && <p role="alert" className="text-xs text-red-400">{error}</p>}
            <FieldDescriptionEditor key={`${field.description}:${field.unit}:${field.description_source}`}
                datasetId={datasetId} field={field} readOnly={readOnly} mirrored={mirrored} onSaved={onSaved} />
            <FieldPrivacyToggle datasetId={datasetId} field={field} readOnly={readOnly} onSaved={onSaved} />
        </div>
    );
}

type SettingsTab = 'general' | 'fields' | 'indexes' | 'versions' | 'segmentation' | 'metrics';

export function DatasetSettingsModal({ dataset, onClose, onViewSamples }: Props) {
    const queryClient = useQueryClient();
    const { user } = useUser();
    // The caller's level in the dataset: display settings, fields and indexes take edit; its name and who has access,
    // manage. A control the level doesn't allow is disabled and says why.
    const level = dataset.access_level;
    const readOnly = !can(level, 'edit');
    const editRefusal = refusal(level, 'edit');
    const manageRefusal = refusal(level, 'manage');
    const [activeTab, setActiveTab] = useState<SettingsTab>('general');
    const [name, setName] = useState(dataset.name);
    const [description, setDescription] = useState(dataset.description || '');
    const [isGlobal, setIsGlobal] = useState(dataset.is_global);
    // The stored level, which a dataset never made global holds at view: switching Visibility to everyone shows it.
    const [everyoneLevel, setEveryoneLevel] = useState(dataset.everyone_level ?? 'view');
    // The last share change's error, shown at the end of the Access section, whichever view of it the user's level
    // gives, until the next change (a share or Save Changes) or the dialog closes.
    const [shareError, setShareError] = useState<string | null>(null);
    const [mediaFields, setMediaFields] = useState<string[]>(dataset.media_fields || ['filepath']);
    const [selectedField, setSelectedField] = useState('');
    // The fields a grid and the sample view open on for everyone, saved with Save Changes. The server refuses one that
    // isn't among the media fields saved with it, so a default whose field is removed above (or one stored outside
    // them) becomes the first media field, which its select shows before the save.
    const [gridField, setGridField] = useState(dataset.grid_media_field);
    const [modalField, setModalField] = useState(dataset.modal_media_field);
    const gridDefault = mediaFields.includes(gridField) ? gridField : mediaFields[0];
    const modalDefault = mediaFields.includes(modalField) ? modalField : mediaFields[0];
    const [segmentationConfig, setSegmentationConfig] = useState<SegmentationConfig>(
        dataset.segmentation_config || {}
    );

    // Fetch schema to get available metadata fields and polygon labels
    const { data: schema } = useQuery({
        queryKey: ['dataset-schema', dataset.id],
        queryFn: async () => (await getDatasetSchema(dataset.id)).fields
    });

    // Filter for filepath fields that aren't already selected
    const availableFields = schema?.filter(field =>
        field.type === 'filepath' &&
        !mediaFields.includes(field.name)
    ) || [];

    const labelFields = useMemo(() => (schema || [])
        .filter(field => field.type === 'detections' || field.type === 'polygons' || field.type === 'masks')
        .map(field => ({ name: field.name, labels: schema?.find(f => f.name === `${field.name}.label`)?.values || [] })), [schema]);
    const segmentationLabels = segmentationLabelChoices(
        schema?.find(f => f.name === 'segmentation.labels')?.values || [], segmentationConfig);


    const [togglingField, setTogglingField] = useState<string | null>(null);
    const [indexStatus, setIndexStatus] = useState<string | null>(null);

    // Indexable fields: number, string, enum and datetime types (not arrays, objects, filepath)
    const indexableFields = useMemo(() => {
        if (!schema) return [];
        const mediaFieldSet = new Set(dataset.media_fields || ['filepath']);
        return schema.filter(f => {
            const origType = (f as SchemaField & { original_type?: string }).original_type || f.type;
            return (origType === 'number' || origType === 'enum' || origType === 'string' || origType === 'datetime' || f.type === 'number' || f.type === 'enum') &&
                !['id', 'created_at', 'last_modified_at', 'media_type'].includes(f.name) &&
                !mediaFieldSet.has(f.name) &&
                !f.name.includes('.');
        });
    }, [schema, dataset.media_fields]);

    const handleToggleIndex = async (fieldName: string, currentlyPromoted: boolean) => {
        setTogglingField(fieldName);
        const action = currentlyPromoted ? 'Removing' : 'Creating';
        setIndexStatus(`${action} index for "${fieldName}"...`);
        try {
            if (currentlyPromoted) {
                await demoteField(dataset.id, fieldName);
            } else {
                await promoteField(dataset.id, fieldName, (waiting_for, waiting_for_kind) => {
                    const waiting = waitingFor({ waiting_for, waiting_for_kind });
                    setIndexStatus(waiting ? `The index for "${fieldName}" is waiting ${waiting}` : `${action} index for "${fieldName}"...`);
                });
            }
            setIndexStatus(`Done — "${fieldName}" ${currentlyPromoted ? 'demoted' : 'promoted'}`);
            queryClient.invalidateQueries({ queryKey: ['dataset-schema', dataset.id] });
            queryClient.invalidateQueries({ queryKey: ['schema'] });
            setTimeout(() => setIndexStatus(null), 3000);
        } catch (e: unknown) {
            setIndexStatus(`Failed: ${(e instanceof Error && e.message) || 'unknown error'}`);
            setTimeout(() => setIndexStatus(null), 5000);
        } finally {
            setTogglingField(null);
        }
    };

    const updateMutation = useMutation({
        mutationFn: (data: Partial<Dataset>) => updateDataset(dataset.id, data),
        onSuccess: (updated) => {
            // Reopening the dialog before the refetch lands must show the saved values, or the next
            // Save writes the old ones back. PATCH returns no sidebar_expand_all or access_level, so keep the cached ones.
            queryClient.setQueryData<Dataset>(['dataset', dataset.id], old => old && {
                ...updated, sidebar_expand_all: old.sidebar_expand_all, access_level: old.access_level,
            });
            queryClient.invalidateQueries({ queryKey: ['dataset', dataset.id] });
            onClose();
        }
    });

    const handleAddField = () => {
        if (selectedField && !mediaFields.includes(selectedField)) {
            setMediaFields([...mediaFields, selectedField]);
            setSelectedField('');
        }
    };

    const handleRemoveField = (field: string) => {
        setMediaFields(mediaFields.filter(f => f !== field));
    };

    const handleSave = () => {
        setShareError(null);
        updateMutation.mutate({
            // The name and who sees the dataset take manage: sent only by a manager, so an editor's save isn't refused.
            ...(manageRefusal ? {} : { name, is_global: isGlobal, everyone_level: everyoneLevel }),
            description,
            media_fields: mediaFields,
            grid_media_field: gridDefault,
            modal_media_field: modalDefault,
            segmentation_config: segmentationConfig
        });
    };

    return (
        <Dialog.Root open={true} onOpenChange={onClose}>
            <Dialog.Portal>
                <Dialog.Overlay className="fixed inset-0 bg-black/50 backdrop-blur-sm z-50" />
                <Dialog.Content className="fixed left-1/2 top-1/2 -translate-x-1/2 -translate-y-1/2 w-full max-w-2xl bg-zinc-900 border border-zinc-800 rounded-xl shadow-2xl z-50 max-h-[85vh] flex flex-col">
                    <Dialog.Title className="text-xl font-bold text-white p-6 pb-0">
                        Dataset Settings
                    </Dialog.Title>

                    {/* Tab Navigation */}
                    <div className="flex gap-1 px-6 pt-4 border-b border-zinc-800">
                        <button
                            onClick={() => setActiveTab('general')}
                            className={`px-4 py-2 text-sm font-medium rounded-t transition-colors ${activeTab === 'general'
                                ? 'bg-zinc-800 text-white border-b-2 border-cyan-500'
                                : 'text-zinc-400 hover:text-white hover:bg-zinc-800/50'
                                }`}
                        >
                            General
                        </button>
                        <button
                            onClick={() => setActiveTab('fields')}
                            className={`px-4 py-2 text-sm font-medium rounded-t transition-colors ${activeTab === 'fields'
                                ? 'bg-zinc-800 text-white border-b-2 border-cyan-500'
                                : 'text-zinc-400 hover:text-white hover:bg-zinc-800/50'
                                }`}
                        >
                            Fields
                        </button>
                        <button
                            onClick={() => setActiveTab('indexes')}
                            className={`px-4 py-2 text-sm font-medium rounded-t transition-colors ${activeTab === 'indexes'
                                ? 'bg-zinc-800 text-white border-b-2 border-cyan-500'
                                : 'text-zinc-400 hover:text-white hover:bg-zinc-800/50'
                                }`}
                        >
                            Indexes
                        </button>
                        <button
                            onClick={() => setActiveTab('versions')}
                            className={`px-4 py-2 text-sm font-medium rounded-t transition-colors ${activeTab === 'versions'
                                ? 'bg-zinc-800 text-white border-b-2 border-cyan-500'
                                : 'text-zinc-400 hover:text-white hover:bg-zinc-800/50'
                                }`}
                        >
                            Versions
                        </button>
                        <button
                            onClick={() => setActiveTab('segmentation')}
                            className={`px-4 py-2 text-sm font-medium rounded-t transition-colors ${activeTab === 'segmentation'
                                ? 'bg-zinc-800 text-white border-b-2 border-cyan-500'
                                : 'text-zinc-400 hover:text-white hover:bg-zinc-800/50'
                                }`}
                        >
                            Visualization
                        </button>
                        <button
                            onClick={() => setActiveTab('metrics')}
                            className={`px-4 py-2 text-sm font-medium rounded-t transition-colors ${activeTab === 'metrics'
                                ? 'bg-zinc-800 text-white border-b-2 border-cyan-500'
                                : 'text-zinc-400 hover:text-white hover:bg-zinc-800/50'
                                }`}
                        >
                            Image metrics
                        </button>
                    </div>

                    {/* Tab Content */}
                    <div className="flex-1 overflow-y-auto p-6">
                        {activeTab === 'fields' && (
                            <div className="space-y-3">
                                <p className="text-sm text-zinc-400">
                                    Change a metadata field&apos;s type: stored values that convert to it are converted (a text
                                    written as a plain number to a number, &quot;true&quot; and &quot;false&quot; to yes/no), and
                                    one that neither fits nor converts refuses the change.
                                    Display overrides and cached statistics are reset; statistics refresh separately.
                                    Native and system fields have fixed types.
                                </p>
                                <p className="text-sm text-zinc-400">
                                    Say what each field means and its unit: the filters show it on the field&apos;s name.
                                    A field whose values are kept from the assistant still shows them here; the assistant
                                    learns what the field means and how many samples have it, never a value.
                                </p>
                                {!schema && <p className="text-sm text-zinc-500">Loading field definitions…</p>}
                                {schema?.map(field => (
                                    <FieldTypeRow key={`${field.name}:${field.declared_type}`} datasetId={dataset.id}
                                        field={field} readOnly={readOnly} mirrored={!!dataset.mirror} onSaved={async () => {
                                            await Promise.all([
                                                queryClient.invalidateQueries({ queryKey: ['dataset-schema', dataset.id] }),
                                                queryClient.invalidateQueries({ queryKey: ['schema'] }),
                                                queryClient.invalidateQueries({ queryKey: ['version-status', dataset.id] }),
                                            ]);
                                        }} />
                                ))}
                            </div>
                        )}
                        {activeTab === 'general' && (
                            <div className="space-y-4">
                                <div>
                                    <label htmlFor="dataset-name" className="block text-sm font-medium text-zinc-400 mb-1">Name</label>
                                    <input
                                        id="dataset-name"
                                        type="text"
                                        value={name}
                                        onChange={e => setName(e.target.value)}
                                        disabled={!!manageRefusal}
                                        title={manageRefusal}
                                        className={`w-full bg-zinc-800 border border-zinc-700 rounded px-3 py-2 text-white focus:outline-none focus:border-zinc-500 ${manageRefusal ? 'opacity-60 cursor-not-allowed' : ''}`}
                                    />
                                </div>

                                <div>
                                    <label htmlFor="dataset-description" className="block text-sm font-medium text-zinc-400 mb-1">Description</label>
                                    <textarea
                                        id="dataset-description"
                                        value={description}
                                        onChange={e => setDescription(e.target.value)}
                                        disabled={readOnly}
                                        title={editRefusal}
                                        className={`w-full bg-zinc-800 border border-zinc-700 rounded px-3 py-2 text-white focus:outline-none focus:border-zinc-500 h-24 ${readOnly ? 'opacity-60 cursor-not-allowed' : ''}`}
                                    />
                                </div>

                                <div>
                                    <label className="block text-sm font-medium text-zinc-400 mb-1">Media Fields</label>
                                    <div className="flex gap-2 mb-2">
                                        <select
                                            aria-label="Media field to add"
                                            value={selectedField}
                                            onChange={e => setSelectedField(e.target.value)}
                                            disabled={readOnly}
                                            title={editRefusal}
                                            className="flex-1 bg-zinc-800 border border-zinc-700 rounded px-3 py-2 text-white focus:outline-none focus:border-zinc-500 disabled:opacity-60"
                                        >
                                            <option value="">Select a field...</option>
                                            {availableFields.map(field => (
                                                <option key={field.name} value={field.name}>
                                                    {field.name}
                                                </option>
                                            ))}
                                        </select>
                                        <button
                                            onClick={handleAddField}
                                            disabled={readOnly || !selectedField}
                                            title={editRefusal}
                                            className="px-4 py-2 bg-zinc-800 hover:bg-zinc-700 text-white rounded border border-zinc-700 transition-colors disabled:opacity-50 disabled:cursor-not-allowed"
                                        >
                                            Add
                                        </button>
                                    </div>
                                    <div className="flex flex-wrap gap-2">
                                        {mediaFields.map(field => (
                                            <div key={field} className="flex items-center gap-2 bg-zinc-800 rounded px-2 py-1 text-sm text-zinc-300 border border-zinc-700">
                                                <span>{field}</span>
                                                <button
                                                    onClick={() => handleRemoveField(field)}
                                                    disabled={readOnly}
                                                    title={editRefusal}
                                                    className="text-zinc-500 hover:text-red-400 disabled:opacity-50 disabled:hover:text-zinc-500 disabled:cursor-not-allowed"
                                                >
                                                    ×
                                                </button>
                                            </div>
                                        ))}
                                    </div>
                                </div>

                                <div>
                                    <div className="flex flex-wrap gap-3">
                                        <div className="flex-1 min-w-[12rem]">
                                            <label htmlFor="dataset-grid-media-field" className="block text-sm font-medium text-zinc-400 mb-1">Grid opens on</label>
                                            <select
                                                id="dataset-grid-media-field"
                                                value={gridDefault ?? ''}
                                                onChange={e => setGridField(e.target.value)}
                                                disabled={readOnly}
                                                title={editRefusal}
                                                className={`w-full bg-zinc-800 border border-zinc-700 rounded px-3 py-2 text-white focus:outline-none focus:border-zinc-500 ${readOnly ? 'opacity-60 cursor-not-allowed' : ''}`}
                                            >
                                                {mediaFields.map(field => <option key={field} value={field}>{field}</option>)}
                                            </select>
                                        </div>
                                        <div className="flex-1 min-w-[12rem]">
                                            <label htmlFor="dataset-modal-media-field" className="block text-sm font-medium text-zinc-400 mb-1">Sample view opens on</label>
                                            <select
                                                id="dataset-modal-media-field"
                                                value={modalDefault ?? ''}
                                                onChange={e => setModalField(e.target.value)}
                                                disabled={readOnly}
                                                title={editRefusal}
                                                className={`w-full bg-zinc-800 border border-zinc-700 rounded px-3 py-2 text-white focus:outline-none focus:border-zinc-500 ${readOnly ? 'opacity-60 cursor-not-allowed' : ''}`}
                                            >
                                                {mediaFields.map(field => <option key={field} value={field}>{field}</option>)}
                                            </select>
                                        </div>
                                    </div>
                                    <p className="text-xs text-zinc-500 mt-1">
                                        The media field everyone sees first. Choosing another in a grid or a sample&apos;s view changes only your own view.
                                    </p>
                                </div>

                                <MapLayoutsSetting dataset={dataset} manageRefusal={manageRefusal} />

                                {/* Who has access, and at what level (backend/access.py). Visibility and the everyone level
                                    are saved with Save Changes; shares change at once. */}
                                <section aria-labelledby="dataset-access-heading" className="space-y-3 border-t border-zinc-800 pt-4">
                                    <h3 id="dataset-access-heading" className="text-sm font-semibold text-zinc-200">Access</h3>
                                    <div className="flex flex-wrap gap-3">
                                        <div className="flex-1 min-w-[12rem]">
                                            <label htmlFor="dataset-visibility" className="block text-sm font-medium text-zinc-400 mb-1">Visibility</label>
                                            <select
                                                id="dataset-visibility"
                                                value={isGlobal ? 'everyone' : 'private'}
                                                onChange={e => setIsGlobal(e.target.value === 'everyone')}
                                                disabled={!!manageRefusal}
                                                title={manageRefusal}
                                                className={`w-full bg-zinc-800 border border-zinc-700 rounded px-3 py-2 text-white focus:outline-none focus:border-zinc-500 ${manageRefusal ? 'opacity-60 cursor-not-allowed' : ''}`}
                                            >
                                                <option value="private">Private</option>
                                                <option value="everyone">Everyone signed in</option>
                                            </select>
                                        </div>
                                        {isGlobal && (
                                            <div className="min-w-[8rem]">
                                                <label htmlFor="dataset-everyone-level" className="block text-sm font-medium text-zinc-400 mb-1">Everyone&apos;s level</label>
                                                <select
                                                    id="dataset-everyone-level"
                                                    value={everyoneLevel}
                                                    onChange={e => setEveryoneLevel(e.target.value as typeof everyoneLevel)}
                                                    disabled={!!manageRefusal}
                                                    title={manageRefusal}
                                                    className={`w-full bg-zinc-800 border border-zinc-700 rounded px-3 py-2 text-white focus:outline-none focus:border-zinc-500 ${manageRefusal ? 'opacity-60 cursor-not-allowed' : ''}`}
                                                >
                                                    {EVERYONE_LEVELS.map(each => <option key={each} value={each}>{levelLabel(each)}</option>)}
                                                </select>
                                            </div>
                                        )}
                                    </div>
                                    <p className="text-xs text-zinc-500">
                                        {isGlobal
                                            ? `Every signed-in user, demo guests included, can open this dataset at ${levelLabel(everyoneLevel)} (a guest at most View).`
                                            : 'Only admins and the users and groups it is shared with can open this dataset.'}
                                    </p>
                                    {manageRefusal ? (
                                        <div data-testid="dataset-access-own" className="text-sm text-zinc-400 space-y-1">
                                            <p>{level ? `You have ${levelLabel(level)} access to this dataset.` : 'Your access to this dataset is loading.'}</p>
                                            <p className="text-xs text-zinc-500">A manager of this dataset or an admin can change who has access.</p>
                                        </div>
                                    ) : (
                                        <DatasetShares datasetId={dataset.id} onError={setShareError} />
                                    )}
                                    {shareError && <p role="alert" data-testid="dataset-access-error" className="text-xs text-red-400">{shareError}</p>}
                                    <AssistantAccess dataset={dataset} manageRefusal={manageRefusal} />
                                </section>
                            </div>
                        )}

                        {activeTab === 'indexes' && (
                            <div className="space-y-4">
                                <div>
                                    <p className="text-sm text-zinc-400 mb-3">
                                        Indexed fields use database indexes for fast filtering on large datasets.
                                        Promote fields you filter on frequently.
                                    </p>
                                </div>

                                <div className="border border-zinc-800 rounded-lg overflow-hidden">
                                    <table className="w-full text-sm">
                                        <thead>
                                            <tr className="bg-zinc-800/50 text-zinc-400 text-left">
                                                <th className="px-3 py-2 font-medium">Field</th>
                                                <th className="px-3 py-2 font-medium">Type</th>
                                                <th className="px-3 py-2 font-medium text-center">Display</th>
                                                <th className="px-3 py-2 font-medium text-center">Indexed</th>
                                            </tr>
                                        </thead>
                                        <tbody>
                                            {indexableFields.map(field => {
                                                const isPromoted = field.is_promoted || false;
                                                // Not indexed until its index is rebuilt in the background (after an upgrade).
                                                const isRebuilding = !isPromoted && !!field.index_rebuilding;
                                                // Not started while a bulk job keeps the dataset's fields (a stopped one too): say which.
                                                const rebuildNote = field.index_rebuild_waiting
                                                    ? `Its index rebuild is waiting: ${field.index_rebuild_waiting}`
                                                    : REBUILDING_NOTE;
                                                const rebuildLabel = field.index_rebuild_waiting ? 'Waiting' : 'Rebuilding';
                                                const isToggling = togglingField === field.name;
                                                return (
                                                    <tr key={field.name} className="border-t border-zinc-800 hover:bg-zinc-800/30">
                                                        <td className="px-3 py-2 text-zinc-200 font-mono text-xs">{field.name}</td>
                                                        <td className="px-3 py-2 text-zinc-400 text-xs">{field.type}</td>
                                                        <td className="px-3 py-2 text-zinc-400 text-xs text-center">
                                                            {((field as SchemaField & { original_type?: string }).original_type === 'number' || field.type === 'number') ? (
                                                                <select
                                                                    aria-label={`Display for ${field.name}`}
                                                                    disabled={readOnly}
                                                                    title={editRefusal}
                                                                    value={field.display_type || 'slider'}
                                                                    onChange={async (e) => {
                                                                        const val = e.target.value === 'slider' ? null : e.target.value;
                                                                        await setFieldDisplayType(dataset.id, field.name, val);
                                                                        queryClient.invalidateQueries({ queryKey: ['dataset-schema', dataset.id] });
                                                                        queryClient.invalidateQueries({ queryKey: ['schema'] });
                                                                    }}
                                                                    className="bg-zinc-800 border border-zinc-700 text-xs text-zinc-300 rounded px-1 py-0.5 disabled:opacity-60"
                                                                >
                                                                    <option value="slider">Slider</option>
                                                                    <option value="enum">Dropdown</option>
                                                                </select>
                                                            ) : (
                                                                <span className="text-zinc-500">
                                                                    {field.type === 'enum' ? 'Dropdown' : '—'}
                                                                </span>
                                                            )}
                                                        </td>
                                                        <td className="px-3 py-2 text-center">
                                                            {readOnly ? (
                                                                <button
                                                                    disabled
                                                                    className={`inline-flex items-center gap-1 px-2 py-0.5 rounded text-xs font-medium cursor-not-allowed ${
                                                                    isPromoted
                                                                        ? 'bg-yellow-400/15 text-yellow-400 border border-yellow-400/30'
                                                                        : isRebuilding ? 'text-cyan-400' : 'text-zinc-600'
                                                                }`} title={isRebuilding ? `${rebuildNote}\n${editRefusal}` : editRefusal}>
                                                                    {isPromoted ? <><Rocket className="w-3 h-3" /> Yes</> : isRebuilding ? rebuildLabel : 'No'}
                                                                </button>
                                                            ) : (
                                                                <button
                                                                    onClick={() => handleToggleIndex(field.name, isPromoted)}
                                                                    disabled={isToggling}
                                                                    className={`inline-flex items-center gap-1 px-2 py-0.5 rounded text-xs font-medium transition-colors ${
                                                                        isToggling ? 'opacity-50 cursor-wait' :
                                                                        isPromoted
                                                                            ? 'bg-yellow-400/15 text-yellow-400 border border-yellow-400/30 hover:bg-yellow-400/25'
                                                                            : isRebuilding
                                                                                ? 'bg-cyan-900/20 text-cyan-400 border border-cyan-800 hover:text-yellow-400 hover:border-yellow-400/30'
                                                                                : 'bg-zinc-800 text-zinc-500 border border-zinc-700 hover:text-yellow-400 hover:border-yellow-400/30'
                                                                    }`}
                                                                    title={isPromoted ? 'Click to remove index' : isRebuilding ? `${rebuildNote} Click to build it now.` : 'Click to add index'}
                                                                    data-testid={isRebuilding ? 'index-rebuilding' : undefined}
                                                                >
                                                                    <Rocket className="w-3 h-3" />
                                                                    {isToggling ? '...' : isPromoted ? 'Yes' : isRebuilding ? rebuildLabel : 'No'}
                                                                </button>
                                                            )}
                                                        </td>
                                                    </tr>
                                                );
                                            })}
                                            {indexableFields.length === 0 && (
                                                <tr>
                                                    <td colSpan={4} className="px-3 py-4 text-center text-zinc-500 text-sm">
                                                        No indexable fields found. Add samples with metadata first.
                                                    </td>
                                                </tr>
                                            )}
                                        </tbody>
                                    </table>
                                </div>

                                {indexStatus && (
                                    <div className={`text-sm px-3 py-2 rounded border ${
                                        indexStatus.startsWith('Done')
                                            ? 'bg-green-900/20 border-green-800 text-green-400'
                                            : indexStatus.startsWith('Failed')
                                                ? 'bg-red-900/20 border-red-800 text-red-400'
                                                : 'bg-cyan-900/20 border-cyan-800 text-cyan-400 animate-pulse'
                                    }`}>
                                        {indexStatus}
                                    </div>
                                )}

                                <div className="text-xs text-zinc-500 space-y-1">
                                    <p>Indexed fields are faster to filter and sort, especially on large datasets.</p>
                                    <p>Non-indexed fields use cached global statistics and may show stale filter ranges.</p>
                                </div>

                                {user?.role === 'admin' && (
                                    <div className="border-t border-zinc-800 pt-4">
                                        <IndexAdvisor datasetId={dataset.id} />
                                    </div>
                                )}
                            </div>
                        )}

                        {activeTab === 'metrics' && (
                            <ImageMetricsPanel datasetId={dataset.id} readOnly={readOnly} editRefusal={editRefusal} />
                        )}

                        {activeTab === 'versions' && (
                            <VersionsPanel datasetId={dataset.id} mirror={dataset.mirror} level={level} onViewSamples={onViewSamples} />
                        )}

                        {activeTab === 'segmentation' && (
                            <div className="space-y-8">
                                <HeatmapOverlayConfig
                                    datasetId={dataset.id}
                                    schema={schema || []}
                                    readOnly={readOnly}
                                    onSaved={() => {
                                        queryClient.invalidateQueries({ queryKey: ['dataset-schema', dataset.id] });
                                        queryClient.invalidateQueries({ queryKey: ['schema'] });
                                    }}
                                />
                                <MaskOverlayConfig
                                    datasetId={dataset.id}
                                    schema={schema || []}
                                    readOnly={readOnly}
                                    onSaved={() => {
                                        queryClient.invalidateQueries({ queryKey: ['dataset-schema', dataset.id] });
                                        queryClient.invalidateQueries({ queryKey: ['schema'] });
                                    }}
                                />
                                <SegmentationSettingsPanel
                                    config={segmentationConfig}
                                    onChange={readOnly ? () => { } : setSegmentationConfig}
                                    labelFields={labelFields}
                                    availableSegmentationLabels={segmentationLabels}
                                    readOnly={readOnly}
                                />
                            </div>
                        )}
                    </div>

                    {/* Footer */}
                    <div className="p-6 pt-0 flex justify-end gap-3 border-t border-zinc-800 mt-auto">
                        {readOnly && (
                            <span className="text-sm text-zinc-500 mr-auto">
                                View only: changing these settings needs edit access to the dataset
                            </span>
                        )}
                        {updateMutation.error && (
                            <span role="alert" className="text-sm text-red-400 mr-auto">{updateMutation.error.message}</span>
                        )}
                        <button
                            onClick={onClose}
                            className="px-4 py-2 text-zinc-400 hover:text-white transition-colors"
                        >
                            {(activeTab === 'versions' || activeTab === 'indexes' || activeTab === 'metrics' || readOnly) ? 'Close' : 'Cancel'}
                        </button>
                        {(activeTab === 'general' || activeTab === 'segmentation') && (
                            <button
                                onClick={handleSave}
                                disabled={readOnly || updateMutation.isPending}
                                title={editRefusal}
                                className="px-4 py-2 bg-white text-black rounded hover:bg-zinc-200 transition-colors disabled:opacity-50 whitespace-nowrap"
                            >
                                {updateMutation.isPending ? 'Saving...' : 'Save Changes'}
                            </button>
                        )}
                    </div>
                </Dialog.Content>
            </Dialog.Portal>
        </Dialog.Root>
    );
}
