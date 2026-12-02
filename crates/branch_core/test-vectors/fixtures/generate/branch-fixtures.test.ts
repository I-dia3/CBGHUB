// Generates the CBG Hub `.branch` fixtures with Branch's OWN packer (packStory / packUniverse), from
// Branch's own synthetic `richStory()` test story (no real user data). Run it inside a throwaway clone of
// the Branch repo, never in the working Branch checkout:
//
//   git clone <path-to-Branch> /tmp/branch-clone && cd /tmp/branch-clone && npm ci
//   cp <cbg-hub>/crates/branch_core/test-vectors/fixtures/generate/branch-fixtures.test.ts src/
//   CBG_FIXTURE_OUT=<cbg-hub>/crates/branch_core/test-vectors/fixtures npx vitest run src/branch-fixtures.test.ts
//
// Outputs:
//   story-schema8.branch    standalone story, schema 8 (Phase 08 shapes): png image + png map
//   story-schema11.branch   standalone story, schema 11: Phase 11 event effects, a WebP image, an unrounded
//                           JS-double map pin, a WriterProfile with decimal stats, byline + contact block
//   universe-v2.branch      universe bundle (format_version 2) with two stories
import { writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { st } from './test/helpers';
import { richStory } from './test/fixtures';
import { loadUniverseOps } from './services/universeOpsLoader';
import { snapshotStory } from './services/project/ProjectService';
import { snapshotUniverse } from './services/project/UniverseProjectService';
import { packStory, packUniverse, readProject } from './services/project/bundle';
import { defaultExportSettings } from './services/export/defaults';
import { defaultProfile } from './services/style/WriterProfileService';

const OUT = process.env.CBG_FIXTURE_OUT;
const OPTS = (n: number) => ({
  saveId: `save_1798761600000_fixture${n}`,
  savedAt: '2027-01-01T00:00:00.000Z',
  appVersion: '0.11.0',
});
const write = (name: string, bytes: Uint8Array) => {
  if (!OUT) throw new Error('set CBG_FIXTURE_OUT');
  writeFileSync(join(OUT, name), bytes);
};
// A minimal RIFF/WEBP header: the bytes only need to round-trip, not decode.
const WEBP = new Uint8Array([0x52, 0x49, 0x46, 0x46, 0x1a, 0, 0, 0, 0x57, 0x45, 0x42, 0x50, 0x56, 0x50, 0x38, 0x4c, 0x0d, 0, 0, 0, 0x2f, 0, 0, 0, 0x10, 0x07, 0x10, 0x11, 0x11, 0x88, 0x88, 0xfe, 0x07, 0]);

describe('CBG Hub fixtures', () => {
  it('story-schema8.branch', async () => {
    const { storyId } = await richStory('Fixture Story Eight');
    const { bytes, manifest } = await packStory(await snapshotStory(storyId), OPTS(1));
    expect(manifest.schema_version).toBe(8);
    expect((await readProject(bytes)).kind).toBe('story');
    write('story-schema8.branch', bytes);
  });

  it('story-schema11.branch', async () => {
    const { storyId } = await richStory('Fixture Story Eleven');
    const snap = await snapshotStory(storyId);
    const t = snap.tables;
    const event = Object.values(t.events)[0];
    const character = Object.values(t.characters)[0];
    event.effects = [{ character_id: character.id, effect: 'dies' }] as never; // Phase 11 data
    const location = Object.values(t.locations)[0];
    location.map_coordinates = { xPercent: 100 / 3, yPercent: 0.1 + 0.2 }; // unrounded JS doubles
    const key = 'img_1798761600000_fixturewebp';
    t.image_assets[key] = {
      ...Object.values(t.image_assets)[0],
      asset_key: key,
      owner_type: 'event',
      owner_id: event.id,
      file_name: 'fixture.webp',
      mime_type: 'image/webp',
      width: 1,
      height: 1,
      byte_size: WEBP.length,
    };
    snap.images[key] = { bytes: WEBP, mime: 'image/webp' };
    t.export_settings[storyId] = {
      ...defaultExportSettings(storyId, 'A. Fixture Writer'),
      contact_block: 'fixture-writer@example.invalid',
      last_updated_at: new Date('2027-01-01T00:00:00.000Z'),
    };
    const profile = defaultProfile();
    profile.id = 'writer_1798761600000_fixture';
    profile.updated_at = '2027-01-01T00:00:00.000Z';
    profile.notes = { ...profile.notes, tone: 'spare', inspirations: 'fixture' };
    profile.prose = {
      ...profile.prose,
      words_analyzed: 1234,
      scenes_analyzed: 3,
      sentence_length: { mean: 12.4, median: 11, p90: 22, stdev: 6.3 },
      paragraph_sentences: { mean: 3.2 },
      dialogue_ratio: 0.27,
      pov: { first: 0.05, second: 0, third: 0.95 },
      tense: { past: 0.88, present: 0.12 },
      lexical_density: 0.51,
      adverb_rate: 0.012,
      signature_words: ['bridge', 'ash'],
      scene_words: { median: 410 },
    };
    snap.writerProfile = profile;
    const { bytes, manifest } = await packStory(snap, OPTS(2));
    expect(manifest.schema_version).toBe(11);
    expect(manifest.entries['data/writer-profile.json']).toBeTruthy();
    expect(Object.keys(manifest.entries).some((n) => n.endsWith('.webp'))).toBe(true);
    expect((await readProject(bytes)).kind).toBe('story');
    write('story-schema11.branch', bytes);
  });

  it('universe-v2.branch', async () => {
    await loadUniverseOps();
    const { storyId } = await richStory('Fixture Universe Story One');
    const worldId = st().worlds[0].id;
    const u = st().createUniverse({ name: 'The Fixture Cycle' }, { storyId, worldId });
    if (!u) throw new Error(st().universeError ?? 'no universe');
    st().openUniverse(u.id);
    st().newStoryInWorld(worldId, 'Fixture Universe Story Two');
    const { bytes, manifest } = await packUniverse(await snapshotUniverse(u.id), OPTS(3));
    expect(manifest.format_version).toBe(2);
    expect(manifest.kind).toBe('universe');
    expect(Object.keys(manifest.entries).filter((n) => n.startsWith('stories/')).length).toBe(2);
    expect((await readProject(bytes)).kind).toBe('universe');
    write('universe-v2.branch', bytes);
  });
});
