'use client';

import { useMutation, useQueryClient } from '@tanstack/react-query';
import { updateDataset, type Dataset } from '@/lib/api';
import type { MapDims } from '@/lib/map-layouts';

/** Changes a dataset's layouts setting: sent at once and alone, at manage level. The cached dataset takes the answer's
 * `map_dims` and `will_remove`. A refusal is the mutation's error, in the server's words. */
export function useChangeMapDims(datasetId: number) {
    const queryClient = useQueryClient();
    return useMutation({
        mutationFn: (map_dims: MapDims) => updateDataset(datasetId, { map_dims }),
        onSuccess: async updated => {
            const queryKey = ['dataset', datasetId];
            // A read sent before the change must not put the old setting back.
            await queryClient.cancelQueries({ queryKey });
            queryClient.setQueryData<Dataset>(queryKey, old => old && {
                ...old, map_dims: updated.map_dims, will_remove: updated.will_remove,
            });
            void queryClient.invalidateQueries({ queryKey });
        },
    });
}
