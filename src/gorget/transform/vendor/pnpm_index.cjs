'use strict';

const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { isDeepStrictEqual } = require('node:util');
const { Packr, Unpackr } = require(process.argv[3]);
const indexDir = process.argv[2];

function normalizeRow(data) {
  // Each row defines its own record slots. Preserve msgpackr's distinction
  // between records (including the manifest) and maps (including file names).
  const decoder = new Unpackr({ structures: [] });
  const index = decoder.unpack(data);
  // msgpackr renames this record field during decode. Refuse a lossy rewrite;
  // a file named __proto__ is a Map key and round-trips without renaming.
  assert(!decoder.structures.some(fields => fields.includes('__proto__')),
    'Unsupported __proto__ record field');
  function clearChecks(files) {
    assert(files instanceof Map, 'Expected pnpm file map');
    for (const file of files.values()) {
      assert(file && Object.getPrototypeOf(file) === Object.prototype, 'Expected pnpm file record');
      delete file.checkedAt;
    }
  }
  clearChecks(index.files);
  if (index.sideEffects != null) {
    assert(index.sideEffects instanceof Map, 'Expected pnpm side-effects map');
    for (const diff of index.sideEffects.values()) {
      if (diff.added != null) clearChecks(diff.added);
    }
  }
  const packed = new Packr({ useRecords: true, moreTypes: true }).pack(index);
  assert(isDeepStrictEqual(new Unpackr().unpack(packed), index), 'pnpm row did not round-trip');
  return packed;
}

function normalizeEntries(dir) {
  for (const item of fs.readdirSync(dir, { withFileTypes: true })) {
    const file = path.join(dir, item.name);
    if (item.isDirectory()) {
      normalizeEntries(file);
      continue;
    }
    assert(item.isFile() && !item.name.startsWith('.tmp'), `Unexpected index entry: ${file}`);
    const original = fs.readFileSync(file);
    assert(original.length >= 5, `Truncated index entry: ${file}`);
    const keyLength = original.readUInt32LE(0);
    assert(keyLength > 0 && keyLength + 4 < original.length, `Invalid index entry: ${file}`);
    const keyBytes = original.subarray(4, 4 + keyLength);
    const key = keyBytes.toString('utf8');
    assert(Buffer.from(key, 'utf8').equals(keyBytes), `Invalid UTF-8 key: ${file}`);
    const keyHash = crypto.createHash('sha256').update(keyBytes).digest('hex');
    assert.equal(
      path.relative(indexDir, file),
      path.join(keyHash.slice(0, 2), keyHash.slice(2)),
      `Index key/path mismatch: ${file}`,
    );
    const row = original.subarray(4 + keyLength);
    const normalized = normalizeRow(row);
    if (!row.equals(normalized)) {
      fs.writeFileSync(file, Buffer.concat([original.subarray(0, 4 + keyLength), normalized]));
    }
  }
}

normalizeEntries(indexDir);
