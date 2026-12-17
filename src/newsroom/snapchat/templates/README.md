# Snapchat news templates

Four 1080×1920 (9:16) templates for Balaconah's Snapchat news posts, approved by Razan on 17 December 2026.
They adapt the 4:5 news templates in the Balaconah design system (claude.ai Design System artifact «Balaconah»): Canela Arabic headlines, Objektiv text, the official colours, the «أخبار» strip and the logo.

`page.html` holds the structure shared by all four; `base.css` the shared design-system styles; each template adds one stylesheet. `newsroom.snapchat.design` fills them and renders the PNG.

| Template | Layout |
|---|---|
| `1-blue-band` | Photo across the top, blue band below with a white headline and caption (like the appointment post) |
| `2-green-beige-card` | Photo on a green ground, light-beige card overlapping its lower edge (like the partnership post) |
| `3-paper-newspaper` | Photo across the top, paper ground below, blue headline, blue logo |
| `4-photo-top-third-blue` | Shorter photo, more room for a larger headline on blue |

Rendered samples are in `../samples/`. Try one: `uv run newsroom snap render --headline "…" --photo photo.jpg`.

## Rules

- **Rotation:** publishing rotates through the four templates in order (1 → 2 → 3 → 4 → 1), carrying on from the last template used, so two posts in a row never share a layout (Razan, 17 Dec 2026).
- **Snapchat safe area:** nothing important goes in the top 192px, the bottom 340px or the outer 65px on each side.
- **Logo:** 90px wide (the design-system minimum), always in the same place: 72px from the left, 360px from the bottom.
- **No logo on the photo.** The photo dominates the top of the frame; the headline and caption sit below it.
- Design-system rules apply: square corners, no shadows or gradients, Western numerals (61.4), «» around names, months written as words.

## Fonts

Set in `config/snapchat.yaml`, one list per role; the first face whose files are all present is used.

- Body text: free «IBM Plex Sans Arabic» (SIL Open Font License, files in `../assets/fonts/`), chosen by Razan on 17 December 2026. The Objektiv files in the design system are trial versions, and Adobe Fonts can't be installed on a server, so Objektiv waits for a server/app licence from «Dalton Maag».
- Headlines: «Canela Arabic» once licensed files are supplied through the `SNAPCHAT_FONTS_DIR` env var; until then IBM Plex Sans Arabic Bold.
- Licensed fonts are never committed: put them in the folder `SNAPCHAT_FONTS_DIR` points to.
