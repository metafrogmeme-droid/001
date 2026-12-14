'use strict';
/**
 * The signal sources a member can choose, read from config/signal_sources.json.
 *
 * ONE FILE, TWO READERS. The bot reads the same file (bot/core/signal_registry.py)
 * to decide which watching chats skip a signal alert; this reader lists the
 * sources on the Account panel and is the only answer to "is this a source
 * id" for a preference, a bot-sync call or a signal event. Both loaders accept
 * and refuse the same documents: tests/test_signal_sources_registry.py runs
 * this file's `parse` beside the bot's.
 *
 * What it hands out is frozen, so no caller can change the registry for the
 * rest of the process.
 */
const fs = require('fs');
const path = require('path');

const FILE = path.join(__dirname, '..', '..', 'config', 'signal_sources.json');
const SCHEMA_VERSION = 1;
const ID = /^[a-z0-9_]{1,32}$/;
const TYPE = /^[A-Z0-9_]{1,64}$/;
const KEYS = ['alert_types', 'id', 'label', 'paper'];
const LABEL_MAX = 60;

class RegistryError extends Error {
  constructor(message) {
    super(message);
    this.name = 'RegistryError';
  }
}

function _plain(v) {
  return v !== null && typeof v === 'object' && !Array.isArray(v);
}

function _sameKeys(obj, keys) {
  const got = Object.keys(obj).sort();
  return got.length === keys.length && got.every((k, i) => k === keys[i]);
}

/** The sources in `doc`, in file order. Throws RegistryError. */
function parse(doc) {
  if (!_plain(doc) || !_sameKeys(doc, ['schema_version', 'sources'])) {
    throw new RegistryError('the registry is an object of schema_version and sources');
  }
  if (doc.schema_version !== SCHEMA_VERSION) throw new RegistryError('unknown schema_version');
  if (!Array.isArray(doc.sources) || !doc.sources.length) {
    throw new RegistryError('sources is a non-empty list');
  }
  const ids = new Set();
  const types = new Set();
  return Object.freeze(doc.sources.map((row) => {
    if (!_plain(row) || !_sameKeys(row, KEYS)) {
      throw new RegistryError('a source has exactly id, label, paper and alert_types');
    }
    const { id, label, paper, alert_types: list } = row;
    if (typeof id !== 'string' || !ID.test(id) || ids.has(id)) {
      throw new RegistryError('a source id is 1-32 of a-z, 0-9 and _, and unique');
    }
    if (typeof label !== 'string' || !label.trim() || label.length > LABEL_MAX) {
      throw new RegistryError('a source label is non-blank text');
    }
    if (typeof paper !== 'boolean') throw new RegistryError('paper is true or false');
    if (!Array.isArray(list) || !list.length) throw new RegistryError('alert_types is a non-empty list');
    for (const t of list) {
      if (typeof t !== 'string' || !TYPE.test(t) || types.has(t)) {
        throw new RegistryError('an alert type is upper-case and belongs to one source');
      }
      types.add(t);
    }
    ids.add(id);
    return Object.freeze({ id, label, paper, alert_types: Object.freeze([...list]) });
  }));
}

let _cache = null;

/** The shipped registry. Throws when it cannot be read or parsed. */
function sources() {
  if (_cache === null) _cache = parse(JSON.parse(fs.readFileSync(FILE, 'utf8')));
  return _cache;
}

function ids() {
  return sources().map((s) => s.id);
}

/** The source with this id, or null. Never a property of Object.prototype. */
function get(id) {
  if (typeof id !== 'string') return null;
  return sources().find((s) => s.id === id) || null;
}

function has(id) {
  return get(id) !== null;
}

module.exports = { parse, sources, ids, get, has, RegistryError, FILE };
