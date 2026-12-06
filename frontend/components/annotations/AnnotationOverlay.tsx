'use client';

import { useState, useEffect, useRef, useCallback } from 'react';
import { parseAnnotations, isOverlayActive, getOverlayColorConfig } from '@/lib/labels';
import { isCalibration } from '@/lib/geometry3d';
import type { AnnotationField, Heatmap, Calibration, Detection } from '@/lib/labels';
import { formatConfidence, generateColor, getColorByAttribute } from '@/lib/annotation-utils';
import { hasMask, maskProblems } from '@/lib/masks-list';
import { holdGridRequests } from '@/lib/mask-requests';
import { AnnotationRenderer } from './AnnotationRenderer';
import { AnnotationTooltip } from './AnnotationTooltip';
import { HeatmapRenderer } from './HeatmapRenderer';
import { ClassProbabilityRenderer } from './ClassProbabilityRenderer';
import { MasksRenderer } from './MasksRenderer';
import { MasksCell, cellMissingText, type CellMissing } from './MasksCell';
import { RetryImg } from '../retry-img';
import { usePictureTries } from '../use-picture-tries';
import { defaultRule, type ClassProbabilities, type ProbabilityView } from '@/lib/class-rules';
import type { SegmentationConfig, FieldColorConfig } from '@/lib/api';

/** A single mask's opacity when its field sets none (MaskRenderer); a list's masks take the same. */
const MASK_OPACITY = 0.6;

interface Props {
    imageSrc: string;
    /** Freedom Ridge sample ID — needed by renderers that fetch media via /api/samples/{id}/media
     *  (heatmaps, and the fixed-up MaskRenderer). Missing id means overlays that rely on
     *  the proxy won't render; the base image still does. */
    sampleId?: number;
    versionId?: number;
    metadata: Record<string, unknown>;
    className?: string;
    colorByAttribute?: string;
    confidenceThreshold?: number;
    activeOverlayFields?: string[];
    /** When false, hide the vector LABELS (detections/polygons/keypoints/classifications)
     *  while leaving mask and heatmap overlays visible. Defaults to true. */
    showLabels?: boolean;
    /** Compact overlay variant for small grid tiles (currently scopes classification
     *  badges to a small bottom-left chip instead of the modal-sized box). */
    compactOverlays?: boolean;
    overlayConfigs?: Record<string, { colormap?: string; range?: [number, number]; opacity?: number } | null>;
    segmentationConfig?: SegmentationConfig;
    /** Class-probability fields shown otherwise than their default rule's class map (the modal's live rules). */
    probabilityViews?: Record<string, ProbabilityView>;
    hiddenAnnotations?: Record<string, Set<number>>;
    // Optional hover callback - when provided, tooltip is handled by parent
    onHover?: (label: string | null, clientX: number, clientY: number) => void;
    onSelect?: (field: string, index: number) => void;
    selectedAnnotation?: { field: string; index: number } | null;
    /** A box to emphasize over the image (e.g. the object whose parent this is), as
     *  [x, y, w, h]; values <= 2 are treated as normalized, like the detection renderer. */
    highlightBox?: [number, number, number, number] | null;
    /** Reports the loaded image's natural pixel size (fires on every image load).
     *  The modal uses it to size its zoom wrapper to the contained dimensions. */
    onImageLoad?: (width: number, height: number) => void;
    /** Draw the masks of masks lists and of boxes that name one in the sample view's way (MasksRenderer). */
    drawMasks?: boolean;
    /** A grid's cell: its image loads lazily and is asked for again when it fails (RetryImg), whatever overlay is on,
     *  as a cell with none does; and its masks are drawn in the grid's way (MasksCell), once its image has loaded. */
    inCell?: boolean;
    /** The list positions of a field's masks whose file could not be loaded (drawMasks). */
    onMaskFailures?: (field: string, failed: number[]) => void;
}

/**
 * Main annotation overlay container
 * Automatically detects and renders all annotation fields from metadata
 */
export function AnnotationOverlay({
    imageSrc,
    sampleId,
    versionId,
    metadata,
    className = '',
    colorByAttribute,
    confidenceThreshold = 0,
    activeOverlayFields,
    showLabels = true,
    compactOverlays = false,
    overlayConfigs,
    segmentationConfig,
    probabilityViews,
    hiddenAnnotations = {},
    onHover: parentHoverCallback,
    onSelect,
    selectedAnnotation,
    highlightBox,
    onImageLoad,
    drawMasks = false,
    inCell = false,
    onMaskFailures,
}: Props) {
    const [imageSize, setImageSize] = useState({ width: 0, height: 0 });
    const [annotations, setAnnotations] = useState<AnnotationField[]>([]);

    // Tooltip hover state
    const [tooltipState, setTooltipState] = useState<{
        label: string | null;
        x: number;
        y: number;
        visible: boolean;
    }>({ label: null, x: 0, y: 0, visible: false });

    // Parse metadata for annotation fields
    useEffect(() => {
        const detected = parseAnnotations(metadata);
        // eslint-disable-next-line react-hooks/set-state-in-effect -- deliberate sync: re-derive annotation fields whenever the sample's metadata prop changes
        setAnnotations(detected);
    }, [metadata]);

    // Handle image load to get dimensions
    const handleImageLoad = (e: React.SyntheticEvent<HTMLImageElement>) => {
        const img = e.currentTarget;
        const dimensions = {
            width: img.naturalWidth,
            height: img.naturalHeight
        };
        setImageSize(dimensions);
        onImageLoad?.(dimensions.width, dimensions.height);
    };

    // Handle annotation hover for tooltip
    // If parentHoverCallback is provided, use raw SVG-relative coords for internal state
    // but also forward client coords to parent for proper tooltip positioning during zoom
    const handleAnnotationHover = (label: string | null, x: number, y: number, event?: React.MouseEvent) => {
        // Update internal state (for fallback tooltip)
        setTooltipState({
            label,
            x,
            y,
            visible: label !== null
        });

        // If parent callback provided, forward with client coordinates
        if (parentHoverCallback && event) {
            parentHoverCallback(label, event.clientX, event.clientY);
        } else if (parentHoverCallback) {
            // No event available (e.g., mouse leave), still notify parent
            parentHoverCallback(label, 0, 0);
        }
    };

    // Get color config for a specific field
    const getFieldColorConfig = (fieldName: string): FieldColorConfig | undefined => {
        return getOverlayColorConfig(segmentationConfig, fieldName, annotations.find(ann => ann.fieldName === fieldName)?.type);
    };

    // Get mask targets for a field (for ID -> name lookups)
    const getFieldMaskTargets = (fieldName: string): Record<string, string> | undefined => {
        return segmentationConfig?.mask_targets?.[fieldName] ||
            segmentationConfig?.default_mask_targets;
    };

    const hasAnnotations = annotations.length > 0;

    // The masks drawn in one canvas a field (MasksRenderer), under the boxes and taking no pointer: box fields' masks
    // first, then masks lists, as boxes are drawn before masks.
    const shownMaskFields = drawMasks || inCell
        ? [
            ...annotations.filter(ann => ann.type === 'detections' && Array.isArray(ann.data) && ann.data.some(hasMask)),
            ...annotations.filter(ann => ann.type === 'masks' && Array.isArray(ann.data)),
        ].filter(ann => isOverlayActive(ann.fieldName, activeOverlayFields, metadata))
        : [];
    const maskFields = imageSize.width > 0 ? shownMaskFields : [];
    const maskColors = (ann: AnnotationField): string[] => {
        const config = getFieldColorConfig(ann.fieldName);
        return (ann.data as Detection[]).map(element => {
            const label = typeof element?.label === 'string' ? element.label : '';
            if (ann.type === 'detections' && colorByAttribute) {
                return getColorByAttribute(element, colorByAttribute) || generateColor(label);
            }
            return config?.valueColors?.[label] || generateColor(label);
        });
    };
    // Hover over a mask of a list: read on this container (the canvases take no pointer), only where no box or other
    // overlay took the pointer, and looked up in the field's array of which mask is on top. A box's own mask is hovered
    // with its box, not apart from it.
    const imageRef = useRef<HTMLImageElement>(null);
    const maskLookups = useRef(new Map<string, (clientX: number, clientY: number) => number>());
    const maskHovered = useRef(false);
    const registerLookup = (field: string, lookup: ((clientX: number, clientY: number) => number) | null) => {
        if (lookup) maskLookups.current.set(field, lookup);
        else maskLookups.current.delete(field);
    };
    const listFields = inCell ? [] : maskFields.filter(ann => ann.type === 'masks');
    // A cell's one mark (rule 11.3): what each of its drawn fields does not draw, by kind.
    const [cellMissing, setCellMissing] = useState<Record<string, CellMissing>>({});
    const noteCellMissing = useCallback((field: string, missing: CellMissing) => setCellMissing(prev => {
        const was = prev[field];
        if (was && was.failed === missing.failed && was.undrawable === missing.undrawable && was.unchecked === missing.unchecked) {
            return prev;
        }
        return { ...prev, [field]: missing };
    }), []);
    // A cell with masks to show gets the grid's module and workers ready while its image loads, so its first mask is
    // asked for as soon as the image is in.
    const cellWillDrawMasks = inCell && shownMaskFields.length > 0;
    useEffect(() => {
        if (cellWillDrawMasks) void import('@/lib/mask-grid').then(grid => grid.prepareCellMasks());
    }, [cellWillDrawMasks]);
    const missingInCell = maskFields.reduce<CellMissing>((sum, ann) => {
        const field = cellMissing[ann.fieldName];
        return field
            ? { failed: sum.failed + field.failed, undrawable: sum.undrawable + field.undrawable, unchecked: sum.unchecked + field.unchecked }
            : sum;
    }, { failed: 0, undrawable: 0, unchecked: 0 });
    const missingCount = missingInCell.failed + missingInCell.undrawable + missingInCell.unchecked;
    const handleMaskPointer = (e: React.MouseEvent<HTMLDivElement>) => {
        let label: string | null = null;
        if (e.target === e.currentTarget || e.target === imageRef.current) {
            for (const ann of [...listFields].reverse()) {
                const index = maskLookups.current.get(ann.fieldName)?.(e.clientX, e.clientY) ?? -1;
                const element = index >= 0 ? (ann.data as Record<string, unknown>[])[index] : undefined;
                if (!element) continue;
                const text = typeof element.label === 'string' ? element.label : '';
                label = typeof element.confidence === 'number' ? `${text} ${formatConfidence(element.confidence)}` : text;
                break;
            }
        }
        if (label !== null) {
            const rect = e.currentTarget.getBoundingClientRect();
            maskHovered.current = true;
            handleAnnotationHover(label, e.clientX - rect.left, e.clientY - rect.top, e);
        } else if (maskHovered.current) {
            maskHovered.current = false;
            handleAnnotationHover(null, 0, 0, e);
        }
    };
    const handleMaskPointerLeave = () => {
        if (!maskHovered.current) return;
        maskHovered.current = false;
        handleAnnotationHover(null, 0, 0);
    };

    // A media load that fails (missing file, not an image) showed only the browser's broken-image
    // glyph on black. Reset per image, the React "adjust state while
    // rendering" form.
    const [failedSrc, setFailedSrc] = useState<string | null>(null);
    const failed = failedSrc === imageSrc;
    // The sample view's picture is asked for again as a grid tile is (contract g18, rule 5): only after its last try
    // does the view say it failed, and ask for a session check, as a tile does. (A cell's picture is RetryImg's.)
    const picture = usePictureTries(imageSrc, () => {
        setFailedSrc(imageSrc);
        window.dispatchEvent(new Event('fridge:check-session'));
    });

    // An open sample goes first (rule 11.9): from the moment the sample view shows a sample with masks of fields whose
    // eye is on, the grid starts no further mask request until each of them is drawn or has failed; then, or when the
    // sample is closed, another opened, or its image fails, the grid goes on. Its own reads take its queue of six.
    const waitingFields = !inCell && sampleId !== undefined
        ? shownMaskFields.filter(ann => {
            const list = ann.data as unknown[];
            return maskProblems(list, ann.type === 'detections').some((problem, index) => {
                const path = (list[index] as { maskPath?: unknown } | null)?.maskPath;
                return problem === null && typeof path === 'string' && path !== '';
            });
        }).map(ann => ann.fieldName)
        : [];
    // What has loaded is kept by sample and version (rule 12.10): a field counts once it has reported for this sample;
    // one turned off drops out of what is waited for (and of the record, so turned on again it holds until it reports).
    const sampleKey = !inCell && sampleId !== undefined ? `${sampleId}|${versionId ?? ''}` : '';
    const [loadedFields, setLoadedFields] = useState<{ key: string; fields: string[] }>({ key: '', fields: [] });
    if (loadedFields.key === sampleKey && loadedFields.fields.some(field => !waitingFields.includes(field))) {
        setLoadedFields({ key: sampleKey, fields: loadedFields.fields.filter(field => waitingFields.includes(field)) });
    }
    const loaded = loadedFields.key === sampleKey ? loadedFields.fields : [];
    const holdGrid = sampleKey !== '' && !failed && waitingFields.some(field => !loaded.includes(field));
    useEffect(() => (holdGrid ? holdGridRequests() : undefined), [holdGrid, sampleKey]);
    const noteMasksLoaded = (field: string) => setLoadedFields(prev => (prev.key === sampleKey
        ? (prev.fields.includes(field) ? prev : { key: sampleKey, fields: [...prev.fields, field] })
        : { key: sampleKey, fields: [field] }));

    return (
        <div
            className={`relative ${className}`}
            onMouseMoveCapture={listFields.length > 0 ? handleMaskPointer : undefined}
            onMouseLeave={listFields.length > 0 ? handleMaskPointerLeave : undefined}
        >
            {/* Base image. A cell's is the grid's own tile image, lazy and retried, which says itself when it gives up. */}
            {inCell ? (
                <RetryImg
                    src={imageSrc}
                    alt="Sample"
                    className="w-full h-full object-contain"
                    loading="lazy"
                    onLoad={handleImageLoad}
                    // Retries exhausted (see RetryImg): a failed media load may mean the session expired.
                    onError={() => window.dispatchEvent(new Event('fridge:check-session'))}
                />
            ) : (
                // eslint-disable-next-line @next/next/no-img-element -- authenticated media proxy, next/image not applicable
                <img
                    ref={element => {
                        imageRef.current = element;
                        picture.setElement(element);
                    }}
                    src={picture.src}
                    alt="Sample"
                    className="w-full h-full object-contain"
                    data-retry-attempt={picture.attempt || undefined}
                    onLoad={handleImageLoad}
                    onError={picture.onError}
                />
            )}
            {failed && (
                <div
                    className="absolute inset-0 flex items-center justify-center bg-zinc-950 text-sm text-zinc-400"
                    data-testid="media-unavailable"
                >
                    This sample&apos;s media could not be loaded
                </div>
            )}

            {/* Masks of masks lists and of boxes, one canvas a field, under the boxes: a cell's in the grid's way */}
            {sampleId !== undefined && inCell && maskFields.map(ann => (
                <MasksCell
                    key={ann.fieldName}
                    sampleId={sampleId}
                    versionId={versionId}
                    fieldName={ann.fieldName}
                    elements={ann.data as unknown[]}
                    boxes={ann.type === 'detections'}
                    imageSize={imageSize}
                    colors={maskColors(ann)}
                    opacity={overlayConfigs?.[ann.fieldName]?.opacity ?? MASK_OPACITY}
                    onMissing={noteCellMissing}
                />
            ))}
            {inCell && missingCount > 0 && (
                <span
                    data-testid="cell-mask-missing"
                    role="note"
                    title={cellMissingText(missingInCell)}
                    aria-label={cellMissingText(missingInCell)}
                    className="absolute bottom-1 right-1 z-10 rounded bg-black/70 px-1 text-[10px] leading-4 text-amber-400 pointer-events-auto"
                >
                    ! {missingCount}
                </span>
            )}
            {sampleId !== undefined && !inCell && maskFields.map(ann => (
                <MasksRenderer
                    key={ann.fieldName}
                    sampleId={sampleId}
                    versionId={versionId}
                    fieldName={ann.fieldName}
                    elements={ann.data as unknown[]}
                    boxes={ann.type === 'detections'}
                    imageSize={imageSize}
                    colors={maskColors(ann)}
                    opacity={overlayConfigs?.[ann.fieldName]?.opacity ?? MASK_OPACITY}
                    hiddenIndices={hiddenAnnotations[ann.fieldName]}
                    onFailures={onMaskFailures}
                    onLoaded={noteMasksLoaded}
                    registerLookup={registerLookup}
                />
            ))}

            {/* SVG overlay for detections (bounding boxes) */}
            {showLabels && hasAnnotations && imageSize.width > 0 && (
                <svg
                    className="absolute inset-0 pointer-events-none"
                    viewBox={`0 0 ${imageSize.width} ${imageSize.height}`}
                    preserveAspectRatio="xMidYMid meet"
                    style={{
                        width: '100%',
                        height: '100%',
                        position: 'absolute',
                        top: 0,
                        left: 0,
                        overflow: 'visible'
                    }}
                >
                    {annotations
                        .filter(ann => ann.type === 'detections')
                        .filter(ann => isOverlayActive(ann.fieldName, activeOverlayFields, metadata))
                        .map((ann, idx) => (
                            <AnnotationRenderer
                                key={`${ann.fieldName}-${idx}`}
                                type={ann.type}
                                data={ann.data}
                                imageSize={imageSize}
                                colorByAttribute={colorByAttribute}
                                confidenceThreshold={confidenceThreshold}
                                colorConfig={getFieldColorConfig(ann.fieldName)}
                                hiddenIndices={hiddenAnnotations[ann.fieldName]}
                                onHover={handleAnnotationHover}
                                onSelect={(index) => onSelect?.(ann.fieldName, index)}
                                selectedIndex={selectedAnnotation?.field === ann.fieldName ? selectedAnnotation.index : undefined}
                            />
                        ))}
                </svg>
            )}

            {showLabels && imageSize.width > 0 && isCalibration(metadata.calibration) && (
                <svg data-testid="cuboid-overlay" className="absolute inset-0 pointer-events-none"
                    viewBox={`0 0 ${imageSize.width} ${imageSize.height}`} preserveAspectRatio="xMidYMid meet"
                    style={{ width: '100%', height: '100%', overflow: 'hidden' }}>
                    {annotations.filter(ann => ann.type === 'cuboids')
                        .filter(ann => isOverlayActive(ann.fieldName, activeOverlayFields, metadata))
                        .map(ann => <AnnotationRenderer key={ann.fieldName} type={ann.type} data={ann.data}
                            calibration={metadata.calibration as Calibration} imageSize={imageSize}
                            colorConfig={getFieldColorConfig(ann.fieldName)} hiddenIndices={hiddenAnnotations[ann.fieldName]}
                            onHover={handleAnnotationHover} onSelect={onSelect ? index => onSelect(ann.fieldName, index) : undefined}
                            selectedIndex={selectedAnnotation?.field === ann.fieldName ? selectedAnnotation.index : undefined} />)}
                </svg>
            )}

            {/* Emphasis box — the clicked object's region drawn over its parent image. */}
            {highlightBox && imageSize.width > 0 && (() => {
                const W = imageSize.width;
                const H = imageSize.height;
                const norm = Math.max(...highlightBox) <= 2;
                const [bx, by, bw, bh] = highlightBox;
                const sw = Math.max(2, W * 0.005);
                return (
                    <svg
                        className="absolute inset-0 pointer-events-none"
                        viewBox={`0 0 ${W} ${H}`}
                        preserveAspectRatio="xMidYMid meet"
                        style={{ width: '100%', height: '100%', position: 'absolute', top: 0, left: 0, overflow: 'visible' }}
                    >
                        <rect
                            x={norm ? bx * W : bx}
                            y={norm ? by * H : by}
                            width={norm ? bw * W : bw}
                            height={norm ? bh * H : bh}
                            fill="none"
                            stroke="#22d3ee"
                            strokeWidth={sw}
                            strokeDasharray={`${sw * 3} ${sw * 2}`}
                        />
                    </svg>
                );
            })()}

            {/* SVG overlay for keypoints */}
            {showLabels && hasAnnotations && imageSize.width > 0 && annotations.some(ann => ann.type === 'keypoints') && (
                <svg
                    className="absolute inset-0 pointer-events-none"
                    viewBox={`0 0 ${imageSize.width} ${imageSize.height}`}
                    preserveAspectRatio="xMidYMid meet"
                    style={{
                        width: '100%',
                        height: '100%',
                        position: 'absolute',
                        top: 0,
                        left: 0,
                        overflow: 'visible'
                    }}
                >
                    {annotations
                        .filter(ann => ann.type === 'keypoints')
                        .filter(ann => !activeOverlayFields || activeOverlayFields.includes('keypoints') || activeOverlayFields.includes(ann.fieldName))
                        .map((ann, idx) => (
                            <AnnotationRenderer
                                key={`${ann.fieldName}-${idx}`}
                                type={ann.type}
                                data={ann.data}
                                imageSize={imageSize}
                                colorConfig={getFieldColorConfig('keypoints')}
                                hiddenIndices={hiddenAnnotations[ann.fieldName]}
                                onSelect={(index) => onSelect?.(ann.fieldName, index)}
                                selectedIndex={selectedAnnotation?.field === ann.fieldName ? selectedAnnotation.index : undefined}
                            />
                        ))}
                </svg>
            )}

            {/* Polygon overlay */}
            {showLabels && hasAnnotations && annotations
                .filter(ann => ann.type === 'polygons')
                .filter(ann => isOverlayActive(ann.fieldName, activeOverlayFields, metadata))
                .map((ann, idx) => (
                    <AnnotationRenderer
                        key={`${ann.fieldName}-${idx}`}
                        type={ann.type}
                        data={ann.data}
                        imageSize={imageSize}
                        colorConfig={getFieldColorConfig(ann.fieldName)}
                        maskTargets={getFieldMaskTargets(ann.fieldName)}
                        hiddenIndices={hiddenAnnotations[ann.fieldName]}
                        onHover={handleAnnotationHover}
                        onSelect={(index) => onSelect?.(ann.fieldName, index)}
                        selectedIndex={selectedAnnotation?.field === ann.fieldName ? selectedAnnotation.index : undefined}
                    />
                ))}

            {/* DOM overlay for classifications — gated on activeOverlayFields like every
                other type, so it only shows when the user enabled that field (was always
                rendering, producing phantom classification labels). */}
            {showLabels && hasAnnotations && (() => {
                const cls = annotations
                    .filter(ann => ann.type === 'classification' || ann.type === 'classifications')
                    .filter(ann => isOverlayActive(ann.fieldName, activeOverlayFields, metadata));
                if (cls.length === 0) return null;
                // One badge per active field, stacked in a single positioned column so
                // multiple classification fields don't overlap (each labeled by field
                // name). Compact = small bottom-left chips for grid tiles; otherwise the
                // modal-sized badge boxes pinned top-right. pointer-events-none so the
                // info badges never block zoom/pan or cell clicks.
                return (
                    <div
                        className={compactOverlays
                            ? 'absolute bottom-1 left-1 z-10 flex flex-col gap-0.5 items-start pointer-events-none max-w-[92%]'
                            : 'absolute top-4 right-4 z-10 flex flex-col gap-2 items-end pointer-events-none'}
                    >
                        {cls.map((ann, idx) => (
                            <AnnotationRenderer
                                key={`${ann.fieldName}-${idx}`}
                                type={ann.type}
                                data={ann.data}
                                imageSize={imageSize}
                                fieldName={ann.fieldName}
                                compact={compactOverlays}
                            />
                        ))}
                    </div>
                );
            })()}

            {/* Canvas overlay for segmentation masks */}
            {hasAnnotations && imageSize.width > 0 && annotations
                .filter(ann => ann.type === 'segmentation')
                // Field-precise: a mask shows only when ITS OWN field name is active.
                // (The canonical field named 'segmentation' additionally honors the
                // 'segmentation.labels' handle.) Earlier field-agnostic 'segmentation'/
                // 'mask' clauses turned EVERY mask on at once — a cross-mask leak.
                .filter(ann => !activeOverlayFields || activeOverlayFields.includes(ann.fieldName) || (ann.fieldName === 'segmentation' && activeOverlayFields.includes('segmentation.labels')))
                .map((ann, idx) => (
                    <div
                        key={`${ann.fieldName}-${idx}`}
                        className="absolute inset-0 pointer-events-auto"
                    >
                        <AnnotationRenderer
                            type={ann.type}
                            data={ann.data}
                            imageSize={imageSize}
                            sampleId={sampleId}
                            versionId={versionId}
                            fieldName={ann.fieldName}
                            colorConfig={getFieldColorConfig(ann.fieldName)}
                            maskTargets={getFieldMaskTargets(ann.fieldName)}
                            opacity={overlayConfigs?.[ann.fieldName]?.opacity}
                            hiddenIndices={hiddenAnnotations[ann.fieldName]}
                            onHover={handleAnnotationHover}
                        />
                    </div>
                ))}

            {/* Class probabilities: the class map from the field's rule (its default, or the modal's live one). */}
            {hasAnnotations && imageSize.width > 0 && sampleId !== undefined && annotations
                .filter(ann => ann.type === 'class_probabilities')
                .filter(ann => !activeOverlayFields || activeOverlayFields.includes(ann.fieldName))
                .map((ann, idx) => {
                    const probabilities = ann.data as ClassProbabilities;
                    const view = probabilityViews?.[ann.fieldName]
                        ?? { rule: defaultRule(segmentationConfig?.class_rules, ann.fieldName), show: 'map' as const };
                    return (
                        <div key={`${ann.fieldName}-${idx}`} className="absolute inset-0 pointer-events-auto">
                            <ClassProbabilityRenderer
                                sampleId={sampleId}
                                versionId={versionId}
                                fieldName={ann.fieldName}
                                probPath={probabilities.probPath}
                                classes={probabilities.classes}
                                imageSize={imageSize}
                                view={view}
                                colorConfig={getFieldColorConfig(ann.fieldName)}
                                maskTargets={getFieldMaskTargets(ann.fieldName)}
                                opacity={overlayConfigs?.[ann.fieldName]?.opacity}
                                onHover={handleAnnotationHover}
                            />
                        </div>
                    );
                })}

            {/* Canvas overlay for heatmap predictions (probability maps, terrain, etc.).
                Explicit field-name toggle — heatmaps don't have a .label sub-field to
                piggyback on, so each overlay name is its own activeOverlayFields entry.
                Gated on `sampleId` because the renderer fetches via /api/samples/{id}/media. */}
            {hasAnnotations && imageSize.width > 0 && sampleId !== undefined && annotations
                .filter(ann => ann.type === 'heatmap')
                .filter(ann => !activeOverlayFields || activeOverlayFields.includes(ann.fieldName))
                .map((ann, idx) => {
                    const hm = ann.data as Heatmap;
                    const cfg = overlayConfigs?.[ann.fieldName];  // UI config overrides metadata defaults
                    return (
                        <div
                            key={`${ann.fieldName}-${idx}`}
                            className="absolute inset-0 pointer-events-auto"
                        >
                            <HeatmapRenderer
                                sampleId={sampleId}
                                versionId={versionId}
                                fieldName={ann.fieldName}
                                imageSize={imageSize}
                                range={cfg?.range ?? hm.range}
                                colormap={cfg?.colormap ?? hm.colormap}
                                opacity={cfg?.opacity}
                                onHover={(value, x, y, event) => {
                                    const label = value !== null ? `${ann.fieldName}: ${value}` : null;
                                    handleAnnotationHover(label, x, y, event);
                                }}
                            />
                        </div>
                    );
                })}

            {/* Hover tooltip - only shown when parent is NOT handling tooltip */}
            {!parentHoverCallback && (
                <AnnotationTooltip
                    label={tooltipState.label}
                    x={tooltipState.x}
                    y={tooltipState.y}
                    visible={tooltipState.visible}
                />
            )}
        </div>
    );
}
