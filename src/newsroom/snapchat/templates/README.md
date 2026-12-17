# Snapchat news templates

One 1080×1920 (9:16) template for Balaconah's Snapchat news posts. Razan approved four on 17 December 2026, then kept only the blue one the same day (decision A15).
It adapts the 4:5 news templates in the Balaconah design system (claude.ai Design System artifact «Balaconah»): Canela Arabic headlines, Objektiv text, the official colours, the news strips and the logo.

`page.html` holds the structure; `base.css` the design-system styles; `1-blue-band.css` the layout. `newsroom.snapchat.design` fills them and renders the PNG.

| Template | Layout |
|---|---|
| `1-blue-band` | Photo always 1080×1000 across the top, blue below with a white headline and caption |

Try one: `uv run newsroom snap render --headline "…" --photo photo.jpg`.

## Rules

- **One template:** every post uses `1-blue-band` (the rotation code stays, with one template in the list).
- **Snapchat safe area:** nothing important goes in the top 192px, the bottom 340px or the outer 65px on each side.
- **Strip:** small (38px), near the top-right corner (150px from the top, 48px from the right); one of «خبر تعيين», «خبر هوية», «شراكة جديدة», «أخبار».
- **Headline** 60px, **caption** 38px. **No source line** on the image (the source goes in the Slack caption).
- **Company logo:** a white tile on the photo, bottom-right, when the story is about one company.
- **Balaconah logo:** 70px wide (smaller than the design system's 90px minimum, at Razan's request), 72px from the left, 230px from the bottom (inside the cautious 340px Snapchat margin, at Razan's request). Text never enters its column.
- Design-system rules apply: square corners, no shadows or gradients, Western numerals (61.4), «» around names, months written as words.

## Fonts

Set in `config/snapchat.yaml`, one list per role; the first face whose files are all present is used.

- Body text: free «IBM Plex Sans Arabic» (SIL Open Font License, files in `../assets/fonts/`), chosen by Razan on 17 December 2026. The Objektiv files in the design system are trial versions, and Adobe Fonts can't be installed on a server, so Objektiv waits for a server/app licence from «Dalton Maag».
- Headlines: «Canela Arabic» once licensed files are supplied through the `SNAPCHAT_FONTS_DIR` env var; until then IBM Plex Sans Arabic Bold.
- Licensed fonts are never committed: put them in the folder `SNAPCHAT_FONTS_DIR` points to.
