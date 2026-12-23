// Run with: node --test tests/image-resizer-logo-only.test.cjs
/* eslint-disable @typescript-eslint/no-require-imports -- A CommonJS test, as node --test runs it. */
// The image resizer serves only the logo (contract g37, rule 3), pinned in the source. Data images must not be resized
// or altered by the front end: a sample's image is shown as the server sends it. So:
// - `next/image` (and `next/legacy/image`), the components that send an image through Next's resizer (/_next/image),
//   are imported only by the two files that show the logo. Imports are read by TypeScript's parser, so a comment or a
//   string that names the module is not one.
// - The images config, as Next itself loads it for `next start` and `next dev` (next.config.ts transpiled, run and given
//   Next's defaults by Next's own loader, each in a child process), lets the resizer have /logo.png alone, with no query
//   string: no other local pattern, no remotePatterns, no domains, Next's default loader, no loaderFile and Next's
//   default images.path (each of these widens or reroutes the resizer). Next's defaults are read from configs Next loads
//   the same way: one with nothing set, and one that allows the logo alone, to which Next adds by itself the patterns
//   of images imported into the app's own code (the build's static media, not data). A setting that resizes nothing
//   (images.unoptimized) is stricter, not wider.
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const ts = require('typescript');

const FRONTEND = path.join(__dirname, '..');
const WHY = 'Data images must not be resized or altered by the front end';
const LOGO_FILES = ['app/login/page.tsx', 'components/header.tsx'];
const RESIZER_MODULE = /^next\/(legacy\/)?image(\.js)?$/;
const SOURCE = /\.(?:[cm]?[jt]s|[jt]sx)$/;
const LOGO_PATTERN = { pathname: '/logo.png', search: '' };

// --- Imports ---

/** Every source file of the front end: not node_modules, nor a dot folder (a build's output, its caches). */
function sourceFiles(dir = FRONTEND) {
    const found = [];
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        const full = path.join(dir, entry.name);
        if (entry.isDirectory()) {
            if (entry.name !== 'node_modules' && !entry.name.startsWith('.')) found.push(...sourceFiles(full));
        } else if (entry.isFile() && SOURCE.test(entry.name)) {
            found.push(full);
        }
    }
    return found;
}

/** The modules a file imports, as the parser reads them: import and export ... from, import = require(), import(),
 * require() and import types, each with a literal module name. */
function importsOf(fileName, text) {
    const kind = /\.tsx$/.test(fileName) ? ts.ScriptKind.TSX : /\.[cm]?jsx?$/.test(fileName) ? ts.ScriptKind.JSX : ts.ScriptKind.TS;
    const source = ts.createSourceFile(fileName, text, ts.ScriptTarget.Latest, false, kind);
    const literal = node => (node && (ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node)) ? node.text : null);
    const modules = [];
    const visit = node => {
        let name = null;
        if (ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) {
            name = literal(node.moduleSpecifier);
        } else if (ts.isImportEqualsDeclaration(node) && ts.isExternalModuleReference(node.moduleReference)) {
            name = literal(node.moduleReference.expression);
        } else if (ts.isCallExpression(node)) {
            const callee = node.expression;
            if (callee.kind === ts.SyntaxKind.ImportKeyword || (ts.isIdentifier(callee) && callee.text === 'require')) {
                name = literal(node.arguments[0]);
            }
        } else if (ts.isImportTypeNode(node) && ts.isLiteralTypeNode(node.argument)) {
            name = literal(node.argument.literal);
        }
        if (name !== null) modules.push(name);
        ts.forEachChild(node, visit);
    };
    visit(source);
    return modules;
}

test('the import scan finds every form of import and nothing in comments or strings', () => {
    const probe = [
        "import Image from 'next/image';",
        "import type { ImageProps } from 'next/legacy/image';",
        "export { default } from 'next/image.js';",
        "import Legacy = require('next/legacy/image');",
        "const later = () => import('next/image');",
        'const old = require(`next/legacy/image`);',
        "type Props = import('next/image').ImageProps;",
        "// import Image from 'next/image';",
        "/* require('next/legacy/image') */",
        "const words = \"import Image from 'next/image'\";",
        "const link = require('next/link');",
        "const avatar = require('next/image-types/global');",
    ].join('\n');
    assert.deepEqual(
        importsOf('probe.tsx', probe).filter(name => RESIZER_MODULE.test(name)),
        ['next/image', 'next/legacy/image', 'next/image.js', 'next/legacy/image', 'next/image', 'next/legacy/image', 'next/image'],
    );
});

test('next/image is imported only by the two files that show the logo', () => {
    const files = sourceFiles();
    assert.ok(files.length > 0, 'the scan found the front end\'s source files');
    const importers = files
        .filter(file => importsOf(file, fs.readFileSync(file, 'utf8')).some(name => RESIZER_MODULE.test(name)))
        .map(file => path.relative(FRONTEND, file).split(path.sep).join('/'))
        .sort();
    const others = importers.filter(file => !LOGO_FILES.includes(file));
    assert.deepEqual(
        others,
        [],
        `${WHY}. next/image and next/legacy/image send an image through Next's resizer (/_next/image): only ` +
            `${LOGO_FILES.join(' and ')}, which show the logo, may import them. Also imported by: ${others.join(', ')}`,
    );
});

// --- The images config, as Next loads it ---

// Each config is loaded in a child process of its own: Next keeps loaded configs in a cache whose key tells a custom
// config only from none, so a second custom config in the same process would get the first one's answer. Its argv: the
// phase, then a custom config as JSON (none: the app's own next.config.ts). It prints one line `IMAGES <json>` and exits.
const LOAD = `
const loadConfig = require('next/dist/server/config').default;
const [phase, custom] = process.argv.slice(1);
loadConfig(phase, process.cwd(), custom ? { customConfig: JSON.parse(custom) } : {}).then(
    config => process.stdout.write('\\nIMAGES ' + JSON.stringify(config.images) + '\\n', () => process.exit(0)),
    error => {
        console.error(error);
        process.exit(1);
    },
);
`;

/** The images config Next's own loader resolves for the app's next.config.ts, or for `custom` in its place. */
function loadedImages(phase, custom) {
    const args = ['-e', LOAD, phase, ...(custom ? [JSON.stringify(custom)] : [])];
    const out = execFileSync(process.execPath, args, { cwd: FRONTEND, encoding: 'utf8', timeout: 120_000 });
    const line = out.split('\n').find(text => text.startsWith('IMAGES '));
    assert.ok(line, `Next's config loader printed no images config: ${out}`);
    return JSON.parse(line.slice('IMAGES '.length));
}

const patternText = ({ pathname, search }) => JSON.stringify({ pathname, search });

/** What in the app's images config lets the resizer have more than the logo, or sends it elsewhere. */
function widenings({ app, untouched, logoOnly }) {
    if (app.unoptimized === true) return []; // The resizer resizes nothing: stricter, not wider.
    const allowed = new Set((logoOnly.localPatterns ?? []).map(patternText));
    const found = [];
    for (const pattern of app.localPatterns ?? []) {
        if (!allowed.has(patternText(pattern))) found.push(`images.localPatterns allows ${patternText(pattern)}`);
    }
    if ((app.remotePatterns ?? []).length) found.push(`images.remotePatterns allows ${JSON.stringify(app.remotePatterns)}`);
    if ((app.domains ?? []).length) found.push(`images.domains allows ${JSON.stringify(app.domains)}`);
    if (app.loader !== untouched.loader) found.push(`images.loader is ${JSON.stringify(app.loader)}, not Next's ${JSON.stringify(untouched.loader)}`);
    if (app.loaderFile) found.push(`images.loaderFile is ${JSON.stringify(app.loaderFile)}`);
    if (app.path !== untouched.path) found.push(`images.path is ${JSON.stringify(app.path)}, not Next's ${JSON.stringify(untouched.path)}`);
    return found;
}

const { PHASE_PRODUCTION_SERVER, PHASE_DEVELOPMENT_SERVER } = require('next/constants');

for (const phase of [PHASE_PRODUCTION_SERVER, PHASE_DEVELOPMENT_SERVER]) {
    test(`the images config, as Next loads it (${phase}), lets the resizer have /logo.png alone`, () => {
        const app = loadedImages(phase);
        const untouched = loadedImages(phase, {});
        const logoOnly = loadedImages(phase, { images: { localPatterns: [LOGO_PATTERN] } });
        // The references are what they say: Next kept the logo's pattern in the config that allows the logo alone.
        assert.ok(
            (logoOnly.localPatterns ?? []).some(pattern => patternText(pattern) === patternText(LOGO_PATTERN)),
            `Next's loader keeps the logo's pattern in a config that allows the logo alone: ${JSON.stringify(logoOnly.localPatterns)}`,
        );
        // And the check tells them apart: the logo alone passes it, and Next's default (every local path) does not.
        assert.deepEqual(widenings({ app: logoOnly, untouched, logoOnly }), [], 'a config that allows the logo alone passes');
        assert.notDeepEqual(widenings({ app: untouched, untouched, logoOnly }), [], 'Next\'s default config does not pass');
        const found = widenings({ app, untouched, logoOnly });
        assert.deepEqual(
            found,
            [],
            `${WHY}. next.config.ts must let Next's image resizer (/_next/image) have /logo.png alone, with no query ` +
                `string; as Next loads it (${phase}): ${found.join('; ')}`,
        );
    });
}
