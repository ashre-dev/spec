# "Hand it to your assistant" (Remotion)

A one-minute, plain-language film: a shopper in a park finds a sweater, isn't ready to buy, and hands the wish
to their AI assistant instead of saving it for later. The assistant keeps checking real, checked shops through
ASHRE, hears about the shop's price drop through the catalog's change feed, and asks before buying.

Made with [Remotion](https://www.remotion.dev) (React). Remotion is free for individuals and companies with up
to three employees; larger companies need a Remotion company licence.

```
uv run python scripts/video-park/build_story.py   # record the shop, product and prices from a real run
cd scripts/video-park && npm ci
npm run studio                                     # live preview in the browser
npm run render                                     # out/ashre-hand-it-over.mp4 (1920×1080, 30 fps)
node stills.mjs 3 9 14                             # review stills (seconds) in out/
```

Kuura Knitwear is a fictional demo shop. The hosted ASHRE service is not public yet.
