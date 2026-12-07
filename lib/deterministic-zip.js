"use strict";

const fs = require("node:fs");
const path = require("node:path");
const zlib = require("node:zlib");

// Small, dependency-free ZIP writer used for Kodi distributions.  Kodi only
// needs ordinary UTF-8 filenames and files below the ZIP64 limit, so keeping
// this implementation deliberately narrow makes builds reproducible on
// Windows, Linux and the server without relying on a system `zip` binary.

const CRC_TABLE = new Uint32Array(256);
for (let index = 0; index < 256; index += 1) {
  let value = index;
  for (let bit = 0; bit < 8; bit += 1) value = (value & 1) ? 0xedb88320 ^ (value >>> 1) : value >>> 1;
  CRC_TABLE[index] = value >>> 0;
}

function crc32(bytes) {
  let value = 0xffffffff;
  for (const byte of bytes) value = CRC_TABLE[(value ^ byte) & 0xff] ^ (value >>> 8);
  return (value ^ 0xffffffff) >>> 0;
}

function dosDate() {
  // 1980-01-01 00:00:00, the earliest valid DOS timestamp.
  return { time: 0, date: 33 };
}

function normalizeName(name) {
  const normalized = String(name).replaceAll(path.sep, "/");
  if (!normalized || normalized.startsWith("/") || normalized.split("/").includes("..")) throw new Error("ZIP_ENTRY_PATH_INVALID");
  return normalized;
}

function makeEntry(name, bytes) {
  const filename = normalizeName(name);
  const source = Buffer.isBuffer(bytes) ? bytes : Buffer.from(bytes);
  const compressed = zlib.deflateRawSync(source, { level: 9 });
  const method = compressed.length < source.length ? 8 : 0;
  const payload = method === 8 ? compressed : source;
  return { name: filename, nameBytes: Buffer.from(filename, "utf8"), source, payload, method, crc: crc32(source) };
}

function u16(value) { const result = Buffer.alloc(2); result.writeUInt16LE(value, 0); return result; }
function u32(value) { const result = Buffer.alloc(4); result.writeUInt32LE(value >>> 0, 0); return result; }

function createZip(entries) {
  const normalized = entries.map((entry) => makeEntry(entry.name, entry.bytes)).sort((left, right) => left.name.localeCompare(right.name));
  if (!normalized.length) throw new Error("ZIP_EMPTY");
  const localParts = [];
  const centralParts = [];
  let offset = 0;
  const { time, date } = dosDate();
  for (const entry of normalized) {
    entry.offset = offset;
    const local = Buffer.concat([
      u32(0x04034b50), u16(20), u16(0), u16(entry.method), u16(time), u16(date), u32(entry.crc),
      u32(entry.payload.length), u32(entry.source.length), u16(entry.nameBytes.length), u16(0), entry.nameBytes, entry.payload,
    ]);
    localParts.push(local);
    offset += local.length;
  }
  const centralOffset = offset;
  for (const entry of normalized) {
    const central = Buffer.concat([
      u32(0x02014b50), u16(20), u16(20), u16(0), u16(entry.method), u16(time), u16(date), u32(entry.crc),
      u32(entry.payload.length), u32(entry.source.length), u16(entry.nameBytes.length), u16(0), u16(0), u16(0), u16(0), u32(0), u32(entry.offset), entry.nameBytes,
    ]);
    centralParts.push(central);
    offset += central.length;
  }
  const centralBytes = Buffer.concat(centralParts);
  const end = Buffer.concat([u32(0x06054b50), u16(0), u16(0), u16(normalized.length), u16(normalized.length), u32(centralBytes.length), u32(centralOffset), u16(0)]);
  return Buffer.concat([...localParts, centralBytes, end]);
}

function createZipFile(filePath, entries) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true, mode: 0o750 });
  fs.writeFileSync(filePath, createZip(entries), { mode: 0o640 });
  return filePath;
}

function listZipEntries(bytes) {
  const source = Buffer.isBuffer(bytes) ? bytes : fs.readFileSync(bytes);
  const result = [];
  let offset = 0;
  while (offset + 4 <= source.length) {
    const signature = source.readUInt32LE(offset);
    if (signature === 0x04034b50) {
      const nameLength = source.readUInt16LE(offset + 26);
      const extraLength = source.readUInt16LE(offset + 28);
      const compressedSize = source.readUInt32LE(offset + 18);
      result.push(source.subarray(offset + 30, offset + 30 + nameLength).toString("utf8"));
      offset += 30 + nameLength + extraLength + compressedSize;
    } else if (signature === 0x02014b50) {
      const nameLength = source.readUInt16LE(offset + 28);
      const extraLength = source.readUInt16LE(offset + 30);
      const commentLength = source.readUInt16LE(offset + 32);
      offset += 46 + nameLength + extraLength + commentLength;
    } else if (signature === 0x06054b50) break;
    else throw new Error("ZIP_SIGNATURE_INVALID");
  }
  return result;
}

module.exports = { createZip, createZipFile, crc32, listZipEntries };
