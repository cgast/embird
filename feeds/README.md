# Declarative Feed Packs

EmBird supports Git-versioned, community-curated RSS feed packs (inspired by Kagi News's `core_feeds.py`).

Place `.yaml`, `.yml`, or `.json` files in this directory (`FEEDS_DIR`, default `feeds/`).

## Syncing Feeds

- **Via CLI:**
  ```bash
  python -m app.services.feed_sync
  ```
- **Via Admin API:**
  ```bash
  curl -X POST http://localhost:8000/api/feeds/sync \
    -H "Authorization: Bearer <token>"
  ```
- **Automatically on startup:** set `AUTO_SYNC_FEEDS_ON_STARTUP=true`.

## Schema

```yaml
slug: world
name: World
language: en
description: Global news and international affairs
feeds:
  - name: Reuters World
    url: https://feeds.reuters.com/Reuters/worldNews
    type: rss
    scrape_full_text: false
```

For balanced, multi-perspective story synthesis, aim for **15–25+ diverse RSS feeds per topic**.
