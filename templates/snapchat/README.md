# Snapchat news templates

Four 1080×1920 (9:16) templates for Balaconah's Snapchat news posts, approved by Razan on 17 December 2026.
They adapt the 4:5 news templates in the Balaconah design system (claude.ai Design System artifact «Balaconah»): Canela Arabic headlines, Objektiv text, the official colours, the «أخبار» strip and the logo.

| File | Layout |
|---|---|
| `1-blue-band.html` | Photo across the top, blue band below with a white headline and caption (like the appointment post) |
| `2-green-beige-card.html` | Photo on a green ground, light-beige card overlapping its lower edge (like the partnership post) |
| `3-paper-newspaper.html` | Photo across the top, paper ground below, blue headline, blue logo |
| `4-photo-top-third-blue.html` | Shorter photo, more room for a larger headline on blue |

Rendered samples are in `samples/`.

## Rules

- **Rotation:** publishing rotates through the four templates in order (1 → 2 → 3 → 4 → 1), carrying on from the last template used, so two posts in a row never share a layout (Razan, 17 Dec 2026).
- **Snapchat safe area:** nothing important goes in the top 192px, the bottom 340px or the outer 65px on each side.
- **Logo:** 90px wide (the design-system minimum), always in the same place: 72px from the left, 360px from the bottom.
- **No logo on the photo.** The photo dominates the top of the frame; the headline and caption sit below it.
- Design-system rules apply: square corners, no shadows or gradients, Western numerals (61.4), «» around names, months written as words.

## Still to do before the renderer uses these

- Text and photo are sample content; `{{photo}}` marks the photo slot. The renderer will fill the headline, caption, source and date.
- `assets/` (fonts and logos) is not committed yet. The Objektiv files in the design system are trial versions, so the licence needs confirming first.
