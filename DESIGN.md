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
- **Accent:** `#E8590C` orange (Aarin's standing accent). Used for: brand shield, fleet spend bar, "spent" chart bars, primary buttons (Verify integrity, Apply live), checkbox accent. Nowhere else.
- **Neutrals (CSS vars in index.html):** bg `#0b0d12`, card `#12151b`, elevated `#171c25`, line `#232935`, ink `#e8eaef`, ink-2 `#9aa1ad`, ink-3 `#6b7280`. Zinc Tailwind classes in JS-generated markup, never slate (slate is blue-tinted and fights the monochrome base).
- **Semantic (decisions only):** ALLOW `#22c55e`, DENY `#ef4444`, HOLD `#f59e0b`. Emergency stop stays red radial; red is the universal e-stop and must not be reused for anything decorative.
- **Spend bars:** neutral `#8b93a1` when healthy, amber above 70%, red above 90%. A bar with color is a bar that needs attention.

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
