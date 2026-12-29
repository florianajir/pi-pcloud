"""Spaces yubal's requests to YouTube and stops once YouTube refuses them.

yubal has no such setting (https://github.com/guillevc/yubal/issues/93), and
retrying every refused song keeps the address flagged.
"""

import time

from yt_dlp.extractor.youtube import YoutubeIE
from yt_dlp.utils import ExtractorError

# 240 songs an hour at most; yt-dlp puts a guest's limit at about 300.
DELAY_S = 15
MAX_REFUSALS = 3
COOLDOWN_S = 12 * 3600
# What yt-dlp says of a refusal aimed at the address, not at the song.
REFUSALS = ("not a bot", "rate-limited by YouTube", "captcha challenge")

_refusals = 0
_resume_at = 0.0


# The underscore keeps yt-dlp from also registering it as an extractor of its own.
class _PacedYoutubeIE(YoutubeIE, plugin_name="pace"):
    def _real_extract(self, url):
        global _refusals, _resume_at
        if time.monotonic() < _resume_at:
            # yubal fails a song at once, without a traceback, on "Sign in".
            message = "YouTube refused the last songs (Sign in check, captcha or rate limit): left alone for now"
            raise ExtractorError(message, expected=True)
        time.sleep(DELAY_S)
        try:
            result = super()._real_extract(url)
        except ExtractorError as error:
            if any(refusal in str(error) for refusal in REFUSALS):
                _refusals += 1
                if _refusals >= MAX_REFUSALS:
                    _refusals = 0
                    _resume_at = time.monotonic() + COOLDOWN_S
                    self.report_warning(f"{MAX_REFUSALS} refusals in a row: no request for {COOLDOWN_S // 3600} h")
            raise
        _refusals = 0
        return result
