import { execFileSync } from 'node:child_process'
import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

const args = process.argv.slice(2)
const option = name => {
    const index = args.indexOf(name)
    return index >= 0 ? args[index + 1] : ''
}

const songlistPath = option('--songlist')
const biliupRepo = option('--biliup-repo')
const expectedSections = Number(option('--expected-sections') || 0)
const expectedSongs = Number(option('--expected-songs') || 0)

if (!songlistPath || !biliupRepo || !expectedSections || !expectedSongs) {
    console.error(
        'Usage: node scripts/validate_biliup_songlist_import.mjs ' +
        '--songlist FILE --biliup-repo DIR --expected-sections N --expected-songs N'
    )
    process.exit(2)
}

const sourceFile = path.join(biliupRepo, 'src', 'utils', 'batchRenameText.ts')
const tscPath = path.join(biliupRepo, 'node_modules', 'typescript', 'bin', 'tsc')
if (!existsSync(sourceFile) || !existsSync(tscPath) || !existsSync(songlistPath)) {
    throw new Error('Missing songlist, biliup parser source, or installed TypeScript compiler')
}

const tempDir = mkdtempSync(path.join(tmpdir(), 'songlist-biliup-import-'))
try {
    execFileSync(
        process.execPath,
        [
            tscPath,
            sourceFile,
            '--module',
            'ESNext',
            '--target',
            'ES2020',
            '--moduleResolution',
            'bundler',
            '--outDir',
            tempDir,
            '--rootDir',
            path.join(biliupRepo, 'src'),
            '--skipLibCheck'
        ],
        { cwd: biliupRepo, stdio: 'inherit' }
    )
    const compiledPath = path.join(tempDir, 'utils', 'batchRenameText.js')
    const { parseBatchRenameTextFileContent } = await import(pathToFileURL(compiledPath).href)
    const parsed = parseBatchRenameTextFileContent(
        readFileSync(songlistPath, 'utf8'),
        songlistPath
    )
    const sections = parsed.sections || []
    const totalSongs = sections.reduce((sum, section) => sum + section.lines.length, 0)
    if (sections.length !== expectedSections || totalSongs !== expectedSongs) {
        throw new Error(
            `Importer mismatch: sections=${sections.length}/${expectedSections} ` +
            `songs=${totalSongs}/${expectedSongs}`
        )
    }
    const ids = sections.map(section => section.featureCode)
    if (new Set(ids).size !== ids.length) {
        throw new Error(`Duplicate feature codes: ${ids.join(',')}`)
    }
    console.log(
        `BILIUP_IMPORT_OK sections=${sections.length} songs=${totalSongs} ` +
        `counts=${sections.map(section => `${section.featureCode}:${section.lines.length}`).join(',')}`
    )
} finally {
    rmSync(tempDir, { recursive: true, force: true })
}
