<!-- Source: the Ledgers Lab design system on Claude (https://claude.ai/artifact/V2DRcs2onXyLk5gonYXHV9), built from ledgerslab-web (src/app/globals.css, src/app/fonts.ts), 19 Dec 2026. Keep this copy and the design system in step. -->

# Ledger's Lab: the UI Bible

The design system for everything Ledger's Lab builds: ledgerslab.ai, Quadrahelm (the command centre, formerly JARVIS), decks, videos and every product to come. Its values come from the live website's code (December 2026). Use it as the default for any new Ledger's Lab interface, and hold every new screen to the principles below.

**Where it is implemented (20 December 2026).** The ledgerslab.ai website uses it in full. Quadrahelm uses only two parts of it. Quadrahelm took on this system's colours and fonts in #157, and AJ had them taken out again in #160. Since #169 (20 December) it has two parts of this system:
- the website blue (#2B4DF0, `signal` in light) on its buttons and live states;
- Inter Tight 600 for the Quadrahelm wordmark.

Otherwise it keeps its own look:
- a navy glass palette (`--bg-solid` `#191D41` in dark, `#F1F3FD` in light);
- Inter, Space Grotesk and JetBrains Mono, self-hosted in `runtime/tower_assets/fonts/`;
- glass panels with soft shadows, and its own status colours (`--good`, `--warn`, `--bad`).

Everything else here is proposed for Quadrahelm, not implemented. Besides the blue and the wordmark font, only the glowing Ledgers Lab logo (#150) is shared. Update this paragraph if Quadrahelm adopts the system.

## The idea in one line

**A calm, dark lab with one living signal.** The void is quiet and precise; the blue core is the one thing that glows and beats, because it stands for the system being alive. Everything else earns its place by being useful.

## Ten principles

1. **One signal.** `signal` (#7b93ff) is the only accent. It marks what is alive, live or needs you: the logo core, focus, links, a running agent, the one action that matters. If two things on a screen are blue, one of them is wrong.
2. **Void first.** Start every surface on `void` (#08090a). Raise with `ink` and `graphite`, separate with `rule` hairlines. Borders, never drop shadows.
3. **The living core.** The Quadrant's blue core glows and beats (see Logo). Nothing else in the UI pulses. Reuse the core as a status light: beating means running, still means idle, dim means stopped.
4. **Glow hugs the edge.** Any glow is tight: a bright rim that fades within a few pixels, never a haze or a cloud behind things. Glow belongs to the core and to the one active item, nowhere else.
5. **Three voices of type.** Display serif (Instrument Serif) for big ideas, a light editorial serif (Source Serif 4) for the story, a precise sans (Inter Tight) for the interface, and mono (IBM Plex Mono) for labels, data and the agent's voice. Never more than three on one screen.
6. **Square by default.** The Quadrant is built on a 36-unit square grid, so marketing surfaces are square (`radius-0`). Product controls soften to `radius-md` (16px) only where touch and forms need it.
7. **Motion with meaning.** Content rises into place (700ms, `cubic-bezier(0.2, 0.7, 0.2, 1)`, 12px, siblings 80ms apart). Big moments are built from parts, like the sign-in intro where four lines assemble the mark and it shatters into cubes. Use one such moment per session at most, and always honour reduced motion.
8. **Evidence on screen.** Show real numbers, exact models, timestamps and sources. Unknown is shown as unknown, never as zero. Every figure can be traced.
9. **Calm density.** Generous section spacing (`space-28` to `space-36` between sections) with dense, aligned data inside panels. One idea per section; one primary action per view.
10. **Humans hold the keys.** Consequential actions taken by a person (merging, stopping all agents, or releasing a payment, which no AI ever does) look deliberate: a filled `signal-strong` button with plain words, never hidden in a menu, always with a clear way back.

## Colour

| Token | Dark | Use |
| --- | --- | --- |
| `void` | #08090a | Page ground |
| `ink` | #0e0f11 | Raised panels |
| `graphite` | #121316 | Cards and dialogs |
| `rule` / `rule-strong` | #2a2c30 / #3a3c40 | Hairlines / control borders |
| `paper` | #f6f6f3 | Primary text, logo, primary button on dark |
| `ash` | #a3a5a9 | Secondary text |
| `dim` | #85878c | Footnotes and metadata (5.3:1 on void) |
| `signal` | #7b93ff | The one accent (6.9:1 on void) |
| `signal-strong` | #2b4df0 | Filled action behind paper text (5.6:1); never as text on void |

The light theme (Paper) is derived for product surfaces and is proposed, not yet used: Quadrahelm's light mode keeps its own palette (see above). The public website is dark only. Status colours (good, warning, bad) are not yet part of the system: Quadrahelm has its own (`--good`, `--warn`, `--bad`). Until the system defines them, keep them muted and always pair them with a word or icon.

Headlines on the website use a silver fill: `linear-gradient(180deg, #ffffff 0%, #8e9094 110%)` clipped to the text. Use it only for display type on the void.

## Type

- **Hero:** Instrument Serif 400, 52–112px, leading 0.93, tracking -0.02em, silver fill.
- **Section heading:** Instrument Serif, 44–80px, leading 0.95.
- **Lede:** Source Serif 4 Light, 19–23px, leading 1.45, at most 40 characters a line.
- **Interface:** Inter Tight 400/500/600, 15px body, 500 for actions.
- **Label:** IBM Plex Mono 500, 12px, uppercase, tracking 0.08em, in `ash`; a leading `>` or a number in `signal` marks the agent's voice ("> Ask the lab", "01 — Technology").

All fonts are self-hosted, with no third-party font requests. The website serves them from the ledgerslab-web repository (`src/fonts/`); Quadrahelm does not use these fonts today (see above).

## Logo

The Quadrant: four white blocks around a blue core on a 36-unit grid, beside the outlined wordmark "Ledgers Lab" (never retype it). The files are in `logos/` (see `logos/README.md`); Quadrahelm uses its own logo files in `runtime/tower_assets/logos/`, which are not identical to these.

- **Glowing core (the brand glow).** Only the core glows; the blocks and wordmark stay crisp `paper`. Two layers, sized from the logo's rendered height h: an inner rim (spread 0.051h, blur 0.103h, full strength) and an outer glow (spread 0.089h, blur 0.31h, 86%).
- **Heartbeat.** The core beats on a 2.4s cycle: up to 118% at 12%, back at 24%, up to 110% at 32%, back at 40%, then rest. It stops under reduced motion.
- **Sizes.** Website header 32px tall; product headers 26px; sign-in 30px. Clear space: one block (10 units) on every side.
- **Icons from the mark.** One block lit in `signal` marks one of the four technologies (Q1 top, Q2 right, Q3 bottom, Q4 left). Its glow is tight: blur 1.3 units at 75% and 0.5 units at full strength.
- **Never:** recolour the blocks, glow the wordmark, put the logo on a plate, rotate it, or set it on a busy picture.

## Motion

| Name | Value | Use |
| --- | --- | --- |
| Rise | 700ms, cubic-bezier(0.2, 0.7, 0.2, 1), 12px | Every entrance; stagger 80ms |
| Heartbeat | 2.4s cycle | The core only |
| Caret | 1.1s, steps(1) | Agent prompt caret |
| Build | 3–5s | Once per session: the mark assembling, then shattering into cubes to reveal the product |

## Components (patterns in use)

- **Primary button (marketing):** `paper` fill, `void` text, Inter Tight 500, 48px tall, 22px side padding, square, hover to pure white.
- **Secondary button:** 1px #4a4c50 border, `paper` text, square; border lightens to `ash` on hover.
- **Product button:** `signal-strong` fill, `paper` text, `radius-md`.
- **Field:** `graphite` ground, `rule-strong` border, `signal` border and focus ring when active.
- **Card:** `graphite` on `void`, 1px `rule`, no shadow.
- **Focus:** 2px `signal` outline, 3px offset, on everything focusable.

## Voice

UK English. Plain, confident and specific; no hype. Say what the system does and what humans keep control of ("Agents never move money, and merges to production are always yours.").

## Accessibility

Text 4.5:1 on its ground in every theme (3:1 at 24px and up, for control borders and focus rings). Never use colour alone for a state. All motion stops under `prefers-reduced-motion`. Touch targets are at least 44px.

## Files in this folder

- `tokens.json`: every colour, type style, spacing step and radius, in both themes, with a usage note for each. Its font paths refer to the website's `src/fonts/` folder.
- `logos/`: the horizontal logo and the Quadrant symbol (see `logos/README.md`).

The fonts (Instrument Serif, Source Serif 4, Inter Tight and IBM Plex Mono, all under the SIL Open Font License) live in the ledgerslab-web repository, `src/fonts/`.
