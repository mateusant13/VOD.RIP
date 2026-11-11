"""The ONE audio-only format spec, shared by every path that wants audio.

WHY THIS IS A MODULE AND NOT A STRING IN EACH CALLER
Three separate call sites wanted audio and each spelled the selector itself.
Two of them used the raw ``bestaudio/best``, which is a defect (below), so a
fix applied to one caller left the other two still burning video bitrate into
a speech recogniser. A single definition cannot drift: the callers now share
one constant, and a test asserts all of them hold that same value.

WHAT ``bestaudio/best`` ACTUALLY DOES — measured, not assumed
yt-dlp reads ``/`` as a fallback CHAIN, and its ``best`` selector means
"best format containing BOTH video and audio". So the moment an extract
returns no audio-only format, the chain silently falls through to a muxed
progressive stream — itag 18 on YouTube, h264+aac — and the caller pulls the
VIDEO bitrate to feed parakeet.

MEASURED on this box, on 10 real YouTube extracts: 0 of 10 offered any
audio-only itag. ffprobe on what was actually fetched: h264 640x360 @
579,939 bps alongside aac @ 48,022 bps. That is ~12x the bytes for a
speech-to-text job, and the failure is SILENT — no error, no warning, just
a slow job that costs bandwidth and looks like it is working.

WHY BOTH RUNGS ARE CONSTRAINED
``bestaudio`` alone is not enough. A real format list on this box also
contains the sb0-sb3 storyboards, which are ``vcodec=none`` too, so a
``vcodec=none``-only tail could hand the transcriber an mhtml storyboard
instead of audio. Hence the tail is ``best[vcodec=none][acodec!=none]``:
still no video, and still genuinely carrying audio.

WHY THAT IS THE SAFER FAILURE
When a format list genuinely has no audio, this spec makes yt-dlp raise
"Requested format is not available". The transcribe worker then REQUEUES.
That is the behaviour we want: the job retries later instead of quietly
downloading five times the data. The unconstrained spelling had the opposite
property — it always succeeded, and always succeeded expensively.
"""
from __future__ import annotations

#: yt-dlp format selector for "audio only, and fail rather than take video".
AUDIO_ONLY_FORMAT_SPEC = "bestaudio/best[vcodec=none][acodec!=none]"

__all__ = ["AUDIO_ONLY_FORMAT_SPEC"]


#: Every audio-only outcome the API can produce, in the order a client should
#: offer them. `container` is the extension written, `codec` the encoder that
#: produced the bytes (`copy` = the platform's own AAC, untouched),
#: `bitrate_kbps` the declared target (None = whatever the source carries).
#:
#: WHY `copy` IS THE DEFAULT (owner request, 2026-11-11): Twitch and YouTube
#: both serve AAC, so a stream copy is the SOURCE ITSELF - zero generations.
#: Every other row is a re-encode, and a re-encode loses exactly the faint
#: narrowband material this project's analysis stages look for. The default is
#: resolved server-side (`resolve_audio_codec`) and ECHOED in the download
#: state, so a caller who omitted the field can see it was not re-encoded.
#:
#: The encoder mapping is read from the installed yt-dlp, not guessed:
#: `ACODECS` in yt_dlp/postprocessor/ffmpeg.py maps m4a->aac, opus->libopus,
#: mp3->libmp3lame, flac->flac, and `FFmpegExtractAudioPP._quality_args` uses
#: `-b:a <q>k` for q > 10 and `-q:a` below that (verified 2026.07.04).
AUDIO_FORMAT_SPECS = (
    {
        "id": "copy",
        "container": "m4a",
        "codec": "copy",
        "bitrate_kbps": None,
        "ffmpeg": "-vn -c:a copy",
        "encode_args": ("-c:a", "copy"),
        "tradeoff": "source AAC stream-copied, bit-exact (default: no generation)",
    },
    {
        "id": "aac",
        "container": "m4a",
        "codec": "aac",
        "bitrate_kbps": 256,
        "ffmpeg": "-vn -c:a aac -b:a 256k",
        "encode_args": ("-c:a", "aac", "-b:a", "256k"),
        "tradeoff": "re-encode to AAC 256k: same container, second generation",
    },
    {
        "id": "opus",
        "container": "opus",
        "codec": "libopus",
        "bitrate_kbps": 160,
        "ffmpeg": "-vn -c:a libopus -b:a 160k",
        "encode_args": ("-c:a", "libopus", "-b:a", "160k"),
        "tradeoff": "re-encode to Opus 160k: smallest, lossy, not the source",
    },
    {
        "id": "mp3",
        "container": "mp3",
        "codec": "libmp3lame",
        "bitrate_kbps": None,
        "ffmpeg": "-vn -c:a libmp3lame -q:a 0",
        "encode_args": ("-c:a", "libmp3lame", "-q:a", "0"),
        "tradeoff": "re-encode to VBR mp3 (max quality): container compatibility only",
    },
    {
        "id": "flac",
        "container": "flac",
        "codec": "flac",
        "bitrate_kbps": None,
        "ffmpeg": "-vn -c:a flac",
        "encode_args": ("-c:a", "flac"),
        "tradeoff": "lossless container of a lossy source: bigger, buys nothing over copy",
    },
)

#: codec id -> container extension. Order is the catalog order.
AUDIO_CODEC_EXT = {spec["id"]: spec["container"] for spec in AUDIO_FORMAT_SPECS}
AUDIO_CODECS = tuple(AUDIO_CODEC_EXT)
#: The zero-loss route, and the default for every audio-only request.
DEFAULT_AUDIO_CODEC = "copy"

_SPECS_BY_ID = {spec["id"]: spec for spec in AUDIO_FORMAT_SPECS}


def resolve_audio_codec(audio_codec: "str | None") -> str:
    """The codec id an audio-only request actually produces.

    Unknown or missing means the DEFAULT, never a silent mp3: a caller that
    omitted the field is told by the echoed state which one it got.
    """
    codec = (audio_codec or "").strip().lower()
    return codec if codec in _SPECS_BY_ID else DEFAULT_AUDIO_CODEC


def audio_formats_catalog() -> list:
    """The list a client enumerates instead of hardcoding a string."""
    return [
        {**spec, "default": spec["id"] == DEFAULT_AUDIO_CODEC}
        for spec in AUDIO_FORMAT_SPECS
    ]


def audio_output_ext(audio_only: bool, audio_codec: "str | None") -> str:
    """Extension an audio-only download writes; 'mp4' for a video download."""
    if not audio_only:
        return "mp4"
    return AUDIO_CODEC_EXT[resolve_audio_codec(audio_codec)]


def audio_postprocessor(audio_codec: "str | None") -> dict:
    """yt-dlp FFmpegExtractAudio options for the requested codec.

    `copy` maps to m4a, where FFmpegExtractAudioPP takes its stream-copy branch
    for an AAC source; `flac` is lossless at the container level (it decodes the
    AAC once and stores the samples exactly, so it adds nothing beyond the AAC
    the platform served); `mp3` asks for VBR max (`-q:a 0`, yt-dlp's
    `preferredquality` below 10 is a VBR level, not a bitrate); `aac` and
    `opus` ask for an explicit bitrate above yt-dlp's 10 kbps VBR threshold."""
    spec = _SPECS_BY_ID[resolve_audio_codec(audio_codec)]
    opts = {"key": "FFmpegExtractAudio", "preferredcodec": spec["container"]}
    bitrate = spec["bitrate_kbps"]
    if spec["id"] == "mp3":
        opts["preferredquality"] = "0"
    elif bitrate is not None:
        opts["preferredquality"] = str(bitrate)
    return opts


#: The container an omitted codec implies: a `.m4a` output means AAC
#: passthrough (the container's own codec), `.opus`/`.mp3`/`.flac` their own.
_IMPLIED_BY_EXT = {".m4a": "copy", ".mp4": "copy", ".mov": "copy", ".m4v": "copy",
                   ".opus": "opus", ".mp3": "mp3", ".flac": "flac"}


def audio_ffmpeg_args(audio_codec: "str | None", output_path: "str | None" = None) -> list:
    """`["-vn", ...]` ffmpeg args for the requested codec - ONE table.

    Every path that hands a file to ffmpeg for an audio-only pull reads this
    function. Measured 2026-11-11: a second hand-written table
    (`ytdlp_hls._audio_encode_args`) fell through to `libmp3lame 192k` for the
    new `opus` id and ffmpeg died with EINVAL "-22 / Unsupported codec id in
    stream 0" writing mp3 into a `.opus` container - the drift the module header
    warns about, caught by the first end-to-end run.
    """
    import os

    codec = (audio_codec or "").strip().lower()
    if not codec:
        ext = os.path.splitext(output_path or "")[1].lower()
        codec = _IMPLIED_BY_EXT.get(ext, DEFAULT_AUDIO_CODEC)
    return ["-vn", *_SPECS_BY_ID[resolve_audio_codec(codec)]["encode_args"]]


def probe_audio(path: str) -> "dict | None":
    """What the FILE actually contains: {container, codec, bitrate_kbps}.

    The request is not the answer - a `copy` of a non-AAC source is transcoded
    by yt-dlp, and a source below the requested bitrate comes out smaller. One
    ffprobe on the finished file turns the echo into a measurement. Best-effort:
    None when ffprobe is missing, and the caller keeps the declared spec.
    """
    import json
    import subprocess

    try:
        from services.ytdlp_ffmpeg import _resolve_ffmpeg_exe, _resolve_ffprobe_exe

        ffprobe = _resolve_ffprobe_exe(_resolve_ffmpeg_exe())
        if not ffprobe:
            return None
        proc = subprocess.run(
            [ffprobe, "-v", "error", "-select_streams", "a:0", "-show_entries",
             "stream=codec_name,bit_rate:format=format_name,bit_rate",
             "-of", "json", path],
            capture_output=True, text=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout or "{}")
        stream = (data.get("streams") or [{}])[0]
        fmt = data.get("format") or {}
        bitrate = stream.get("bit_rate") or fmt.get("bit_rate")
        import os

        return {
            # ffprobe's format_name is a comma list ("mov,mp4,m4a,3gp,mj2") and
            # its last token is not the container a caller can open; the file's
            # own extension is.
            "container": (os.path.splitext(path)[1].lstrip(".") or None),
            "codec": stream.get("codec_name") or None,
            "bitrate_kbps": round(int(bitrate) / 1000) if bitrate else None,
        }
    except Exception:  # noqa: BLE001 - a measurement failure is not a download failure
        return None
