// Generates CBG Hub's image-prompt vectors from Branch's OWN TypeScript (Branch c0c8aaf).
// Run inside a throwaway Branch clone (never the working checkout), like branch-ai-vectors.test.ts:
//
//   cp <cbg-hub>/crates/branch_core/test-vectors/fixtures/generate/branch-image-vectors.test.ts src/
//   CBG_HUB=<cbg-hub> npx vitest run src/branch-image-vectors.test.ts
//
// Writes crates/branch_core/test-vectors/branch-images.json: firstSentence (Intl.Segmenter 'en'),
// trimEnd, defaultStyle, aspectOf and craftPrompt cases that the server's Python port must reproduce.
import { writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { expect, it } from 'vitest';
import { aspectOf, craftPrompt, defaultStyle, IMAGE_STYLES, type ImageSlotType } from './services/images/promptCraft';
import { firstSentence, trimEnd } from './services/text/segment';

const HUB = process.env.CBG_HUB!;

const SENTENCES = [
  '',
  'A ferrywoman.',
  'A ferrywoman who fears deep water. She never learned to swim.',
  'Tall, quiet, and kind!  Nobody knows why.',
  'Is it cursed? Maybe.',
  'Mr. Vell keeps the lighthouse. He is old.',
  'The U.S.A. edition differs. Second sentence.',
  'Version 2.5 arrived. Then 3.0.',
  'She said “run.” Then she ran.',
  'Ellipses… and more. End',
  'e.g. the river runs east. Done.',
  'No terminal punctuation at all',
  'First line\nSecond line. Third.',
  '  Leading spaces. Trailing  ',
  'Wait!!! Really?! Yes.',
  "It's the 'old' bridge (mostly). Next.",
  'Ünïcödé café. Ünd so weiter.',
  '日本語の文。次の文。',
];

const REC = {
  description: 'A ferrywoman who fears deep water. She never learned to swim.',
  capabilities: 'Rows through storms!',
  background: 'Born on the Hollow Reach…',
  flaws: '',
  ecosystem_description: 'Salt marsh and drowned forests. Fog most mornings.',
  governing_principles: 'Memory fades at the river.',
  core_themes: 'Loss, memory',
  narrative_scope: 'Three generations.',
  atmosphere: 'Damp and echoing.',
  narrative_role: 'Where bargains are struck.',
  consequence: 'The bridge closes for a year.',
  planned_summary: 'Mara crosses the bridge.',
  actual_summary: '',
  goals: 'Keep the crossing.',
  methods: 'Tolls and threats.',
  powers: 'Calms the water.',
  history: 'Forged before the flood.',
};
const SLOTS: ImageSlotType[] = ['character', 'world', 'map', 'location', 'event', 'plot_node', 'faction', 'artifact'];

it('writes image prompt vectors', () => {
  expect(IMAGE_STYLES.length).toBe(6);
  const prompts = SLOTS.flatMap((slot, i) => [
    { slot, record: REC, name: 'Mara Vell', style: IMAGE_STYLES[i % 6] },
    {
      slot,
      record: REC,
      name: 'The “Hollow” Reach',
      style: IMAGE_STYLES[(i + 2) % 6],
      setting: 'Late iron age...',
      mood: 'Loss, memory',
      visualStyle: 'Muted watercolour!',
      places: slot === 'map' ? Array.from({ length: 14 }, (_, k) => `Place ${k + 1}`) : undefined,
    },
    { slot, record: {}, name: 'this', style: 'Painterly' as const, setting: '', mood: undefined },
  ]).map((input) => ({ input, prompt: craftPrompt(input as Parameters<typeof craftPrompt>[0]) }));

  writeFileSync(
    join(HUB, 'crates/branch_core/test-vectors/branch-images.json'),
    JSON.stringify(
      {
        description: "Generated from Branch's TypeScript (promptCraft.ts, text/segment.ts). Do not edit.",
        branch_commit: 'c0c8aaf',
        styles: IMAGE_STYLES,
        first_sentence: SENTENCES.map((input) => ({ input, first: firstSentence(input) })),
        trim_end: SENTENCES.map((input) => ({ input, trimmed: trimEnd(input) })),
        default_style: SLOTS.flatMap((slot) =>
          [undefined, 'Cinematic', 'Heraldic', 'Parchment map', 'Nonsense'].map((preferred) => ({
            slot,
            preferred: preferred ?? null,
            style: defaultStyle(slot, preferred),
          }))
        ),
        aspect: SLOTS.map((slot) => ({ slot, aspect: aspectOf(slot) })),
        prompts,
      },
      null,
      2
    ) + '\n'
  );
});
