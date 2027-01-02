import assert from 'node:assert/strict'
import { readFile, readdir } from 'node:fs/promises'
import path from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'

const here = path.dirname(fileURLToPath(import.meta.url))
const appRoot = path.resolve(here, '../app')

// redirect() works by throwing, so a catch that always calls notFound() hides
// the login redirect as well as genuine API failures.
test('catch blocks only turn specific API errors into not found', async () => {
  const entries = await readdir(appRoot, { recursive: true })
  const violations = []
  let checked = 0

  for (const entry of entries.filter((name) => /\.tsx?$/.test(name))) {
    const source = await readFile(path.join(appRoot, entry), 'utf8')
    // The closing brace is matched by the indentation of the catch line.
    const catchBlocks = source.matchAll(
      /^([ \t]*)\} catch(?: \((\w+)\))? \{\n([\s\S]*?)^\1\}/gm,
    )

    for (const [, , errorName, body] of catchBlocks) {
      if (!body.includes('notFound()')) continue
      checked += 1
      if (
        !errorName ||
        !body.includes(`${errorName} instanceof ApiRequestError`) ||
        !body.includes(`throw ${errorName}`)
      ) {
        violations.push(entry)
      }
    }
  }

  assert.ok(checked > 0, 'expected at least one catch block calling notFound()')
  assert.deepEqual(
    violations,
    [],
    `catch blocks must rethrow errors that are not a missing resource:\n${violations.join('\n')}`,
  )
})
