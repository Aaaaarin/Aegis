# Design System: Aegis

## Product Context
- **What this is:** Governance control plane for fleets of financial AI agents. Live operator console: KPIs, agent fleet, decision feed, HITL approvals, audit log, policy config.
- **Who it's for:** Bank risk/ops executives watching a live demo, and hackathon judges. Exec demos always run on this web console, never the CLI.
- **Space/industry:** Financial infrastructure, agent safety. Peers: ops dashboards (Datadog, Grafana), bank back-office tools.
- **Project type:** Dark single-page dashboard served by the FastAPI backend at 127.0.0.1:8000.

## Aesthetic Direction
- **Direction:** Industrial control room on an editorial monochrome base. Data-dense but calm.
- **Decoration level:** Minimal. Typography and one accent do the work.
- **Mood:** Serious infrastructure a regulator would trust. Color means something happened; a calm screen means the fleet is safe.

## Typography
- **UI/Headings:** Instrument Sans (400 to 700). Clean grotesque with more character than system fonts, reads well at dashboard sizes.
- **Data/numbers/hashes:** IBM Plex Mono with `font-variant-numeric: tabular-nums`. All money, counts, latencies, hashes, and table cells are mono. IBM heritage fits fintech gravitas.
- **Loading:** Google Fonts `<link>` in index.html (Instrument Sans 400/500/600/700, IBM Plex Mono 400/500/600).
- **Scale:** root font-size is 17px (this is the zoom fix; all Tailwind rem sizes scale from it). KPI numbers text-5xl mono semibold. Card titles are 12px uppercase with 0.09em tracking (`.card-title`). Body/labels text-sm. Fine print text-xs. Nothing below 11px.

## Color
- **Approach:** Restrained. Monochrome neutrals plus one brand accent. Semantic colors are reserved for decisions only.
- **Accent:** `#E8590C` orange (Aarin's standing accent), unchanged across themes. Used for: brand shield, fleet spend bar, "spent" chart bars, primary buttons (Verify integrity, Apply live), checkbox accent. Nowhere else.
- **Neutrals (CSS vars in index.html), dark (default):** bg `#0b0d12`, card `#12151b`, elevated `#171c25`, line `#232935`, ink `#e8eaef`, ink-2 `#9aa1ad`, ink-3 `#6b7280`. Zinc Tailwind classes in JS-generated markup, never slate (slate is blue-tinted and fights the monochrome base).
- **Neutrals, light:** bg `#f5f6f8`, card `#ffffff`, elevated `#eef0f3`, line `#e1e4ea`, ink `#14171d`, ink-2 `#4b5563`, ink-3 `#6b7280`. Every color is a CSS custom property on `:root`, overridden under `:root[data-theme="light"]`, so components never branch on theme — they read the variable.
- **Semantic (decisions only):** ALLOW/DENY/HOLD get a dark and a light value each (`--ok`/`--deny`/`--hold`), tuned so both meet contrast on their own background. Emergency stop stays red radial in both themes; red is the universal e-stop and must not be reused for anything decorative.
- **Spend bars:** neutral `#8b93a1` when healthy, amber above 70%, red above 90%. A bar with color is a bar that needs attention.
- **Theme toggle:** icon-only, monochrome (`currentColor`), lives in the header next to the operator identity. Defaults to the OS `prefers-color-scheme`; an explicit click persists to `localStorage` and stops following the OS. No flash on load — the theme attribute is set by an inline script before the stylesheet paints.

## Spacing
- **Base unit:** 4px, comfortable density.
- **Cards:** p-6. Grid gaps: gap-6. Section title to content: mb-5. Feed rows py-1.5, audit rows py-1.5.

## Layout
- **Approach:** Grid-disciplined. 12-column grid, agents+chart at 7 cols, feed/approvals at 5, config full width.
- **Max content width:** 1520px, centered (`max-w-[1520px] mx-auto`). Stops the smear on wide monitors.
- **Border radius:** cards 12px, buttons 8px, small controls 6px (rounded-md). No bubble radius on everything.

## Motion
- **Approach:** Minimal-functional. Halt banner pulse, e-stop press-down, 0.12s button hover transitions. Nothing else moves; on a governance console, motion implies an event.

## Rules
- No em dashes in any UI copy.
- Never introduce a second accent color. If something needs emphasis and is not a decision outcome, it gets weight or size, not color.
- Every number is mono tabular. Mixed-font numerals in one row is a defect.

## Decisions Log
| Date | Decision | Rationale |
|------|----------|-----------|
| 2026-08-11 | Initial system created by /design-consultation | Fixed "zoomed out" console: 17px root scale, Instrument Sans + IBM Plex Mono, monochrome + #E8590C accent, p-6/gap-6 spacing, 1520px max width |
| 2026-08-14 | Fleet economics panel + agent dossier drawer. Governance alerts (over-blocked, low-value) are rendered **colorless**: a left rule in `--ink-2` plus weight, never the incident palette. | Semantic color is reserved for decision outcomes, and a governance alert is not a decision, so borrowing red or amber would have made "this control is costing you customers" look like "something is broken". Agent cards became clickable and take a border-weight hover only, for the same reason. The hover rule is written `:root .agent-card:hover` because the light theme overrides the card's arbitrary-hex border class at higher specificity; a bare `.agent-card:hover` loses the cascade and the affordance would exist in dark mode only. |
| 2026-08-15 | Backend writes panel + change-flash. The panel logs the actual database changes per event (agent_tasks insert/claim, audit_log append with hash, ledger posting with resulting balance) in 12px mono; table names stay in `--ink-2`/`--ink-3`, only outcome words use the decision palette. KPI numbers and account balances get one neutral background pulse (`--line` fading to transparent) when their value changes. | Two-screen demo needed the backend's impact to be visible from the stage. The flash is neutral because a changed number is an event but not a decision; color would have promoted every tick to an outcome. Customer screen gained a full application form (identity, address, income) in the same light-register system; the income field feeds the decision, so the rendered credit line is computed, not echoed. | Every color moved to a CSS custom property with a light override; static Tailwind utility colors used in JS-rendered markup (zinc/emerald/red/amber scales, arbitrary-hex classes) get scoped `!important` overrides under `[data-theme="light"]` since they can't be re-authored as vars. Chart.js colors are re-read from the vars on every render since Chart.js state is JS, not CSS. |
