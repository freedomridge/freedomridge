// Stored values no write can make any more, put in by SQL as an older release's writes left them. A write keeps a
// field's type (docs/SDK.md, "A value must fit its field's type"), so the API refuses a text in a number field, or a
// first write whose field mixes a list or an object with other kinds; a database still holds such values until its
// repair has run, and the app must stay safe on them. The app has no route for this: like regions-fixture.ts, it runs
// the backend's own Python with the e2e database. It writes only to the samples named, of the spec's own dataset, and
// only after finding that dataset by its name and id in the database the command reaches, so never elsewhere.
import { execFileSync } from 'node:child_process';
import { apiFetch } from './api';
import { ROOT, backendPython, e2eDatabaseUrl } from './regions-fixture';

// Merges each sample's keys into its metadata, as a sample's PATCH merges them, in one transaction: refused, it writes
// nothing. stdin: {"dataset": id, "name": its name, "samples": [{"sample": id, "metadata": {key: value}}]}.
const PLANT = `
import asyncio, json, sys
import asyncpg
from backend.database import DATABASE_URL

async def main():
    request = json.load(sys.stdin)
    connection = await asyncpg.connect(DATABASE_URL, timeout=5)
    try:
        async with connection.transaction():
            if await connection.fetchval('SELECT id FROM datasets WHERE name = $1', request['name']) != request['dataset']:
                sys.exit("The backend command's database is not the one the e2e API serves: set DATABASE_URL to it")
            status = await connection.execute(
                """UPDATE samples SET metadata = COALESCE(samples.metadata, '{}'::jsonb) || planted.metadata
                   FROM jsonb_to_recordset($2::jsonb) AS planted(sample int, metadata jsonb)
                   WHERE samples.dataset_id = $1 AND samples.id = planted.sample""",
                request['dataset'],
                json.dumps(request['samples']),
            )
            if int(status.split()[-1]) != len(request['samples']):
                sys.exit(f"{status.split()[-1]} of {len(request['samples'])} samples planted: one is not the dataset's")
    finally:
        await connection.close()

asyncio.run(main())
`;

/** Sets the given metadata keys of these samples of the dataset, by SQL, to values the API no longer writes. */
export async function plantMetadata(
    cookie: string,
    datasetId: number,
    samples: Array<{ sample: number; metadata: Record<string, unknown> }>,
): Promise<void> {
    const { name } = await apiFetch(cookie, `/datasets/${datasetId}`);
    const python = backendPython();
    if (!python) throw new Error('No Python environment with the backend found (VIRTUAL_ENV, .venv-e2e or .venv at the repository root)');
    const databaseUrl = e2eDatabaseUrl();
    try {
        execFileSync(python, ['-c', PLANT], {
            cwd: ROOT,
            env: databaseUrl ? { ...process.env, DATABASE_URL: databaseUrl } : process.env,
            input: JSON.stringify({ dataset: datasetId, name, samples }),
            encoding: 'utf8',
            stdio: 'pipe',
            timeout: 30_000,
        });
    } catch (error) {
        throw new Error(`Could not plant the stored values: ${(error as { stderr?: string }).stderr || error}`);
    }
}
