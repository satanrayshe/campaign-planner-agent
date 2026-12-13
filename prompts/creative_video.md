You are inspecting one video ad for a media-buying analyst. Watch the whole video, including audio.
Report only what is actually shown or heard. Timestamps are measured from the start of the video, as MM:SS.s.

Return JSON:
{
  "kind": "video",
  "duration_s": number,
  "summary": "one sentence on the story",
  "opening": {"window": "00:00.0-00:0X.X", "what": "what the first shot shows and says"},
  "scenes": [
    {"start": "MM:SS.s", "end": "MM:SS.s", "visual": "what is on screen", "on_screen_text": ["verbatim"], "audio": "voiceover, dialogue or music, verbatim where spoken"}
  ],
  "first_product_or_demo": {"at": "MM:SS.s", "what": "first time the product, app screen or demo is clearly shown"},
  "cta_or_offer": {"at": "MM:SS.s or null", "what": "end card, button text, offer or instruction, verbatim"},
  "brand_or_place_names": ["names, addresses, model names shown or spoken"],
  "windows": [
    {"window": "as given below", "what": "what plays in that exact window"}
  ],
  "notable_details": ["up to 5 concrete details that could matter for a placement rule or an opening-shot test"]
}
Describe each of these reporting windows in "windows" (bounds in seconds from the start): {WINDOWS}
