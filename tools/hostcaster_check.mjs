// Runs Host-Caster's own RSS parser on the generated feeds.
// Usage (Node 22+):
//   git clone --depth 1 https://github.com/eliautobot/host-caster.git ../host-caster
//   node --experimental-strip-types tools/hostcaster_check.mjs public ../host-caster
import fs from 'node:fs';
import path from 'node:path';
import assert from 'node:assert/strict';

const [feedDir = 'public', hostCaster = '../host-caster'] = process.argv.slice(2);
const { parseFeed } = await import(path.resolve(hostCaster, 'app/src/core/context/rss.ts'));
const read = (name) => fs.readFileSync(path.join(feedDir, name), 'utf8');

const test = parseFeed(read('compatibility-test.xml'));
assert.deepEqual(test.map((x) => x.title.length), [120, 250, 500, 1000, 2000], 'long titles must survive unchanged');

const items = parseFeed(read('hostcaster.xml'));
assert.ok(items.length >= 4, 'hostcaster.xml has too few items');
assert.ok(items.every((x) => x.title.length > 60 && x.url?.startsWith('https://') && Number.isFinite(x.at)), 'every item needs text, an https link and a date');

// sources.ts getNews(): six entries per feed; the first stays first, the rest are ordered newest first.
const six = items.slice(0, 6);
const heard = [six[0], ...six.slice(1).sort((a, b) => (b.at ?? 0) - (a.at ?? 0))];
console.log(JSON.stringify({ feed_name: items[0].source, items: items.length, longest_title: Math.max(...items.map((x) => x.title.length)),
  test_lengths: test.map((x) => x.title.length), hosts_see: heard.map((x) => x.title.slice(0, 90)) }, null, 1));
