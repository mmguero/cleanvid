#!/usr/bin/env python3

import argparse
import base64
import chardet
import codecs
import errno
import json
import os
import shutil
import sys
import re
import pysrt
import shlex
import subprocess
import tempfile
from datetime import datetime
from subliminal import *
from babelfish import Language
from collections import OrderedDict

try:
    from cleanvid.caselessdictionary import CaselessDictionary
except ImportError:
    from caselessdictionary import CaselessDictionary
from itertools import tee

__script_location__ = os.path.dirname(os.path.realpath(__file__))

VIDEO_DEFAULT_PARAMS = '-c:v libx264 -preset slow -crf 22'
AUDIO_DEFAULT_PARAMS = '-c:a aac -ab 224k -ar 44100'
# for downmixing, https://superuser.com/questions/852400 was helpful
AUDIO_DOWNMIX_FILTER = 'pan=stereo|FL=0.8*FC + 0.6*FL + 0.6*BL + 0.5*LFE|FR=0.8*FC + 0.6*FR + 0.6*BR + 0.5*LFE'
SUBTITLE_DEFAULT_LANG = 'eng'
PLEX_AUTO_SKIP_DEFAULT_CONFIG = '{"markers":{},"offsets":{},"tags":{},"allowed":{"users":[],"clients":[],"keys":[]},"blocked":{"users":[],"clients":[],"keys":[]},"clients":{},"mode":{}}'


# thanks https://docs.python.org/3/library/itertools.html#recipes
def pairwise(iterable):
    a, b = tee(iterable)
    next(b, None)
    return zip(a, b)


# above this many characters, the audio filtergraph is passed to ffmpeg in a file instead of on the
# command line (Windows caps the entire command line at 32,767 characters, Linux caps one argument at 128 KiB)
FILTER_COMPLEX_INLINE_MAX = 8192


######## RunProcess ###########################################################
# run a command given as an argument list (no shell, so no quoting of file names is needed)
def RunProcess(args, cwd=None):
    return subprocess.run(args, capture_output=True, text=True, encoding='utf-8', errors='replace', cwd=cwd)


######## FFmpegFilterComplexFileOption ##########################################
# the option for reading a complex filtergraph from a file: -filter_complex_script was deprecated in
# ffmpeg 7.1 in favor of the generic "-/<option> <file>" syntax
def FFmpegFilterComplexFileOption():
    helpResult = RunProcess(['ffmpeg', '-hide_banner', '-h', 'full'])
    return '-filter_complex_script' if '-filter_complex_script' in helpResult.stdout else '-/filter_complex'


######## GetFormatAndStreamInfo ###############################################
def GetFormatAndStreamInfo(vidFileSpec):
    result = None
    if os.path.isfile(vidFileSpec):
        ffprobeResult = RunProcess(
            ['ffprobe', '-loglevel', 'quiet', '-print_format', 'json', '-show_format', '-show_streams', vidFileSpec]
        )
        if ffprobeResult.returncode == 0:
            result = json.loads(ffprobeResult.stdout)
    return result


######## GetAudioStreamsInfo ###############################################
def GetAudioStreamsInfo(vidFileSpec):
    result = None
    if os.path.isfile(vidFileSpec):
        ffprobeResult = RunProcess(
            [
                'ffprobe',
                '-loglevel',
                'quiet',
                '-select_streams',
                'a',
                '-show_entries',
                'stream=index,codec_name,sample_rate,channels,channel_layout:stream_tags=language',
                '-of',
                'json',
                vidFileSpec,
            ]
        )
        if ffprobeResult.returncode == 0:
            result = json.loads(ffprobeResult.stdout)
    return result


######## GetStreamSubtitleMap ###############################################
def GetStreamSubtitleMap(vidFileSpec):
    result = None
    if os.path.isfile(vidFileSpec):
        ffprobeResult = RunProcess(
            [
                'ffprobe',
                '-loglevel',
                'quiet',
                '-select_streams',
                's',
                '-show_entries',
                'stream=index:stream_tags=language',
                '-of',
                'csv=p=0',
                vidFileSpec,
            ]
        )
        if ffprobeResult.returncode == 0:
            # e.g. for ara and chi, "-map 0:5 -map 0:7" or "-map 0:s:3 -map 0:s:5"
            # 2,eng
            # 3,eng
            # 4,eng
            # 5,ara
            # 6,bul
            # 7,chi
            # 8,cze
            # 9,dan
            # 10          <- no language tag
            result = OrderedDict()
            for l in [x.strip().split(',', 1) for x in ffprobeResult.stdout.splitlines() if x.strip()]:
                result[int(l[0])] = l[1] if len(l) > 1 else ''
    return result


######## QualifyAudioParams ###################################################
# Scope the per-stream audio options in an ffmpeg parameter string to a single
# output audio stream, so they don't also land on passthrough audio tracks.
#   "-c:a aac -ab 224k -ar 44100" -> "-c:a:0 aac -b:a:0 224k -ar:a:0 44100"
# Codec-private options with no stream specifier (e.g. "-vbr 4") are left as-is;
# ffmpeg only applies those to streams that are being encoded.
def QualifyAudioParams(params, outAudioIdx=0):
    # aliases that can't take a stream specifier -> their specifier-capable equivalents
    result = re.sub(r'(?<!\S)-acodec(?=\s|$)', '-c:a', params)
    result = re.sub(r'(?<!\S)-ab(?=\s|$)', '-b:a', result)
    result = re.sub(r'(?<!\S)-aq(?=\s|$)', '-q:a', result)
    # audio-only options with no specifier (-ar, -ac)
    result = re.sub(r'(?<!\S)(-a[rc])(?=\s|$)', rf'\1:a:{outAudioIdx}', result)
    # anything specified as ":a" (-c:a, -b:a, -q:a, -profile:a, -ar:a, ...)
    result = re.sub(r'(?<!\S)(-\w+:a)(?=\s|$)', rf'\1:{outAudioIdx}', result)
    return result


######## SplitLanguageIfForced #####################################################
def SplitLanguageIfForced(lang):
    srtLanguageSplit = lang.split(':')
    srtLanguage = srtLanguageSplit[0]
    srtForceIndex = int(srtLanguageSplit[1]) if len(srtLanguageSplit) > 1 else None
    return srtLanguage, srtForceIndex


######## ExtractSubtitles #####################################################
def ExtractSubtitles(vidFileSpec, srtLanguage):
    subFileSpec = ""
    srtLanguage, srtForceIndex = SplitLanguageIfForced(srtLanguage)
    if (streamInfo := GetStreamSubtitleMap(vidFileSpec)) and (
        stream := (
            next(iter([k for k, v in streamInfo.items() if (v == srtLanguage)]), None)
            if not srtForceIndex
            else srtForceIndex
        )
    ):
        subFileParts = os.path.splitext(vidFileSpec)
        subFileSpec = subFileParts[0] + "." + srtLanguage + ".srt"
        ffmpegResult = RunProcess(
            [
                'ffmpeg',
                '-hide_banner',
                '-nostats',
                '-loglevel',
                'error',
                '-y',
                '-i',
                vidFileSpec,
                '-map',
                f'0:{stream}',
                subFileSpec,
            ]
        )
        if (ffmpegResult.returncode != 0) or (not os.path.isfile(subFileSpec)):
            subFileSpec = ""
    return subFileSpec


######## GetSubtitles #########################################################
def GetSubtitles(vidFileSpec, srtLanguage, offline=False):
    subFileSpec = ExtractSubtitles(vidFileSpec, srtLanguage)
    if not os.path.isfile(subFileSpec):
        if offline:
            subFileSpec = ""
        else:
            if os.path.isfile(vidFileSpec):
                subFileParts = os.path.splitext(vidFileSpec)
                srtLanguage, srtForceIndex = SplitLanguageIfForced(srtLanguage)
                subFileSpec = subFileParts[0] + "." + str(Language(srtLanguage)) + ".srt"
                if not os.path.isfile(subFileSpec):
                    video = Video.fromname(vidFileSpec)
                    bestSubtitles = download_best_subtitles([video], {Language(srtLanguage)})
                    if videoSubtitles := bestSubtitles.get(video):
                        save_subtitles(video, [videoSubtitles[0]])

            if subFileSpec and (not os.path.isfile(subFileSpec)):
                subFileSpec = ""

    return subFileSpec


######## UTF8Convert #########################################################
# attempt to convert any text file to UTF-* without BOM and normalize line endings
def UTF8Convert(fileSpec, universalEndline=True):
    # Read from file
    with open(fileSpec, 'rb') as f:
        raw = f.read()

    # Decode
    raw = raw.decode(chardet.detect(raw)['encoding'] or 'utf-8', errors='replace')

    # Remove windows line endings
    if universalEndline:
        raw = raw.replace('\r\n', '\n')

    # Encode to UTF-8
    raw = raw.encode('utf8')

    # Remove BOM
    if raw.startswith(codecs.BOM_UTF8):
        raw = raw.replace(codecs.BOM_UTF8, '', 1)

    # Write to file
    with open(fileSpec, 'wb') as f:
        f.write(raw)


#################################################################################
class VidCleaner(object):
    inputVidFileSpec = ""
    inputSubsFileSpec = ""
    cleanSubsFileSpec = ""
    edlFileSpec = ""
    jsonFileSpec = ""
    tmpSubsFileSpec = ""
    assSubsFileSpec = ""
    outputVidFileSpec = ""
    swearsFileSpec = ""
    swearsPadMillisec = 0
    embedSubs = False
    fullSubs = False
    subsOnly = False
    edl = False
    hardCode = False
    reEncodeVideo = False
    reEncodeAudio = False
    unalteredVideo = False
    subsLang = SUBTITLE_DEFAULT_LANG
    vParams = VIDEO_DEFAULT_PARAMS
    audioStreamIdx = None
    aParams = AUDIO_DEFAULT_PARAMS
    aDownmix = False
    threadsInput = None
    threadsEncoding = None
    plexAutoSkipJson = ""
    plexAutoSkipId = ""
    swearsMap = CaselessDictionary({})
    muteTimeList = []
    jsonDumpList = None

    ######## init #################################################################

    def __init__(
        self,
        iVidFileSpec,
        iSubsFileSpec,
        oVidFileSpec,
        oSubsFileSpec,
        iSwearsFileSpec,
        swearsPadSec=0.0,
        embedSubs=False,
        fullSubs=False,
        subsOnly=False,
        edl=False,
        jsonDump=False,
        subsLang=SUBTITLE_DEFAULT_LANG,
        reEncodeVideo=False,
        reEncodeAudio=False,
        hardCode=False,
        vParams=VIDEO_DEFAULT_PARAMS,
        audioStreamIdx=None,
        aParams=AUDIO_DEFAULT_PARAMS,
        aDownmix=False,
        threadsInput=None,
        threadsEncoding=None,
        plexAutoSkipJson="",
        plexAutoSkipId="",
    ):
        if (iVidFileSpec is not None) and os.path.isfile(iVidFileSpec):
            self.inputVidFileSpec = iVidFileSpec
        else:
            raise IOError(errno.ENOENT, os.strerror(errno.ENOENT), iVidFileSpec)

        if (iSubsFileSpec is not None) and os.path.isfile(iSubsFileSpec):
            self.inputSubsFileSpec = iSubsFileSpec

        if (iSwearsFileSpec is not None) and os.path.isfile(iSwearsFileSpec):
            self.swearsFileSpec = iSwearsFileSpec
        else:
            raise IOError(errno.ENOENT, os.strerror(errno.ENOENT), iSwearsFileSpec)

        self.swearsMap = CaselessDictionary({})
        self.muteTimeList = []

        if (oVidFileSpec is not None) and (len(oVidFileSpec) > 0):
            if os.path.exists(oVidFileSpec) and os.path.samefile(oVidFileSpec, self.inputVidFileSpec):
                raise ValueError(f'Output video file {oVidFileSpec} is the same file as the input video')
            self.outputVidFileSpec = oVidFileSpec
            if os.path.isfile(self.outputVidFileSpec):
                os.remove(self.outputVidFileSpec)

        if (oSubsFileSpec is not None) and (len(oSubsFileSpec) > 0):
            if (
                self.inputSubsFileSpec
                and os.path.exists(oSubsFileSpec)
                and os.path.samefile(oSubsFileSpec, self.inputSubsFileSpec)
            ):
                raise ValueError(f'Output subtitle file {oSubsFileSpec} is the same file as the input subtitles')
            self.cleanSubsFileSpec = oSubsFileSpec
            if os.path.isfile(self.cleanSubsFileSpec):
                os.remove(self.cleanSubsFileSpec)

        self.swearsPadMillisec = round(swearsPadSec * 1000.0)
        self.embedSubs = embedSubs
        self.fullSubs = fullSubs
        self.subsOnly = subsOnly or edl or (plexAutoSkipJson and plexAutoSkipId)
        self.edl = edl
        self.jsonDumpList = [] if jsonDump else None
        self.plexAutoSkipJson = plexAutoSkipJson
        self.plexAutoSkipId = plexAutoSkipId
        self.reEncodeVideo = reEncodeVideo
        self.reEncodeAudio = reEncodeAudio
        self.hardCode = hardCode
        self.subsLang = subsLang
        self.vParams = vParams
        self.audioStreamIdx = audioStreamIdx
        self.aParams = aParams
        self.aDownmix = aDownmix
        self.threadsInput = threadsInput
        self.threadsEncoding = threadsEncoding
        if self.vParams.startswith('base64:'):
            self.vParams = base64.b64decode(self.vParams[7:]).decode('utf-8')
        if self.aParams.startswith('base64:'):
            self.aParams = base64.b64decode(self.aParams[7:]).decode('utf-8')

    ######## del ##################################################################
    def __del__(self):
        if (not os.path.isfile(self.outputVidFileSpec)) and (not self.unalteredVideo):
            if os.path.isfile(self.cleanSubsFileSpec):
                os.remove(self.cleanSubsFileSpec)
            if os.path.isfile(self.edlFileSpec):
                os.remove(self.edlFileSpec)
            if os.path.isfile(self.jsonFileSpec):
                os.remove(self.jsonFileSpec)
        if os.path.isfile(self.tmpSubsFileSpec):
            os.remove(self.tmpSubsFileSpec)
        if os.path.isfile(self.assSubsFileSpec):
            os.remove(self.assSubsFileSpec)

    ######## CreateCleanSubAndMuteList #################################################
    def CreateCleanSubAndMuteList(self):
        if (self.inputSubsFileSpec is None) or (not os.path.isfile(self.inputSubsFileSpec)):
            raise IOError(
                errno.ENOENT,
                f"Input subtitle file unspecified or not found ({os.strerror(errno.ENOENT)})",
                self.inputSubsFileSpec,
            )

        subFileParts = os.path.splitext(self.inputSubsFileSpec)

        self.tmpSubsFileSpec = subFileParts[0] + "_utf8" + subFileParts[1]
        shutil.copy2(self.inputSubsFileSpec, self.tmpSubsFileSpec)
        UTF8Convert(self.tmpSubsFileSpec)

        if not self.cleanSubsFileSpec:
            self.cleanSubsFileSpec = subFileParts[0] + "_clean" + subFileParts[1]

        if not self.edlFileSpec:
            cleanSubFileParts = os.path.splitext(self.cleanSubsFileSpec)
            self.edlFileSpec = cleanSubFileParts[0] + '.edl'

        if (self.jsonDumpList is not None) and (not self.jsonFileSpec):
            cleanSubFileParts = os.path.splitext(self.cleanSubsFileSpec)
            self.jsonFileSpec = cleanSubFileParts[0] + '.json'

        lines = []

        with open(self.swearsFileSpec) as f:
            lines = [line.rstrip('\n') for line in f]

        for line in lines:
            lineMap = [x.strip() for x in line.split("|")]
            # skip blank lines: an empty key would match the empty string at every word boundary
            if lineMap[0]:
                self.swearsMap[lineMap[0]] = lineMap[1] if len(lineMap) > 1 else "*****"

        # entries are literal words/phrases, not regular expressions
        replacer = (
            re.compile(r'\b(' + '|'.join(re.escape(x) for x in self.swearsMap.keys()) + r')\b', re.IGNORECASE)
            if len(self.swearsMap) > 0
            else None
        )

        subs = pysrt.open(self.tmpSubsFileSpec)
        # sort by time and renumber from 1: the logic below assumes chronological order, and some .srt files
        # aren't (e.g., an ad appended at the end but timed at the start) or omit index numbers, which pysrt
        # would otherwise write back out as "None" (ffmpeg won't read a subtitle file that starts that way)
        subs.clean_indexes()
        newSubs = pysrt.SubRipFile()
        newTimestampPairs = []

        # append a dummy sub at the very end so that pairwise can peek and see nothing
        # (integer start/end are milliseconds to pysrt; place it past the last sub's padded end)
        dummyStart = max((sub.end.ordinal for sub in subs), default=0) + self.swearsPadMillisec + 1000
        subs.append(
            pysrt.SubRipItem(
                index=len(subs) + 1,
                start=dummyStart,
                end=dummyStart + 1000,
                text='Fin',
            )
        )

        # for each subtitle in the set
        # if text contains profanity...
        # OR if the next text contains profanity and lies within the pad ...
        # OR if the previous text contained profanity and lies within the pad ...
        # then include the subtitle in the new set
        prevNaughtySub = None
        for sub, subPeek in pairwise(subs):
            newText = replacer.sub(lambda x: self.swearsMap[x.group()], sub.text) if replacer else sub.text
            newTextPeek = (
                (replacer.sub(lambda x: self.swearsMap[x.group()], subPeek.text) if replacer else subPeek.text)
                if (subPeek is not None)
                else None
            )
            # this sub contains profanity, or
            if (
                (newText != sub.text)
                or
                # we have defined a pad, and
                (
                    (self.swearsPadMillisec > 0)
                    and (newTextPeek is not None)
                    and
                    # the next sub contains profanity and is within pad seconds of this one, or
                    (
                        (
                            (newTextPeek != subPeek.text)
                            and ((subPeek.start.ordinal - sub.end.ordinal) <= self.swearsPadMillisec)
                        )
                        or
                        # the previous sub contained profanity and is within pad seconds of this one
                        (
                            (prevNaughtySub is not None)
                            and ((sub.start.ordinal - prevNaughtySub.end.ordinal) <= self.swearsPadMillisec)
                        )
                    )
                )
            ):
                subScrubbed = newText != sub.text
                if subScrubbed and (self.jsonDumpList is not None):
                    self.jsonDumpList.append(
                        {
                            'old': sub.text,
                            'new': newText,
                            'start': str(sub.start),
                            'end': str(sub.end),
                        }
                    )
                newSub = sub
                newSub.text = newText
                newSubs.append(newSub)
                if subScrubbed:
                    prevNaughtySub = sub
                    newTimes = [
                        pysrt.SubRipTime.from_ordinal(max(0, sub.start.ordinal - self.swearsPadMillisec)).to_time(),
                        pysrt.SubRipTime.from_ordinal(sub.end.ordinal + self.swearsPadMillisec).to_time(),
                    ]
                else:
                    prevNaughtySub = None
                    newTimes = [sub.start.to_time(), sub.end.to_time()]
                newTimestampPairs.append(newTimes)
            else:
                if self.fullSubs:
                    newSubs.append(sub)
                prevNaughtySub = None

        # renumber from 1 (when not writing full subs, the kept items' original indexes have gaps)
        newSubs.clean_indexes()
        newSubs.save(self.cleanSubsFileSpec)
        if self.jsonDumpList is not None:
            with open(self.jsonFileSpec, "w") as f:
                f.write(
                    json.dumps(
                        {
                            "now": datetime.now().isoformat(),
                            "edits": self.jsonDumpList,
                            "media": {
                                "input": self.inputVidFileSpec,
                                "output": self.outputVidFileSpec,
                                "ffprobe": GetFormatAndStreamInfo(self.inputVidFileSpec),
                            },
                            "subtitles": {
                                "input": self.inputSubsFileSpec,
                                "output": self.cleanSubsFileSpec,
                            },
                        },
                        indent=4,
                    )
                )

        self.muteTimeList = []
        edlLines = []
        plexDict = json.loads(PLEX_AUTO_SKIP_DEFAULT_CONFIG) if self.plexAutoSkipId and self.plexAutoSkipJson else None

        if plexDict:
            plexDict["markers"][self.plexAutoSkipId] = []
            plexDict["mode"][self.plexAutoSkipId] = "volume"

        # Append one at the very end of the file to work with pairwise
        newTimes = [pysrt.SubRipTime.from_ordinal(subs[-1].end.ordinal).to_time(), None]
        newTimestampPairs.append(newTimes)

        for timePair, timePairPeek in pairwise(newTimestampPairs):
            lineStart = (
                (timePair[0].hour * 60.0 * 60.0)
                + (timePair[0].minute * 60.0)
                + timePair[0].second
                + (timePair[0].microsecond / 1000000.0)
            )
            lineEnd = (
                (timePair[1].hour * 60.0 * 60.0)
                + (timePair[1].minute * 60.0)
                + timePair[1].second
                + (timePair[1].microsecond / 1000000.0)
            )
            lineStartPeek = (
                (timePairPeek[0].hour * 60.0 * 60.0)
                + (timePairPeek[0].minute * 60.0)
                + timePairPeek[0].second
                + (timePairPeek[0].microsecond / 1000000.0)
            )
            self.muteTimeList.append(
                "afade=enable='between(t,"
                + format(lineStart, '.3f')
                + ","
                + format(lineEnd, '.3f')
                + ")':t=out:st="
                + format(lineStart, '.3f')
                + ":d=10ms"
            )
            self.muteTimeList.append(
                "afade=enable='between(t,"
                + format(lineEnd, '.3f')
                + ","
                + format(lineStartPeek, '.3f')
                + ")':t=in:st="
                + format(lineEnd, '.3f')
                + ":d=10ms"
            )
            if self.edl:
                edlLines.append(f"{format(lineStart, '.3f')}\t{format(lineEnd, '.3f')}\t1")
            if plexDict:
                plexDict["markers"][self.plexAutoSkipId].append(
                    {"start": round(lineStart * 1000.0), "end": round(lineEnd * 1000.0), "mode": "volume"}
                )
        if self.edl and (len(edlLines) > 0):
            with open(self.edlFileSpec, 'w') as edlFile:
                for item in edlLines:
                    edlFile.write(f"{item}\n")
        if plexDict and (len(plexDict["markers"][self.plexAutoSkipId]) > 0):
            json.dump(
                plexDict,
                open(self.plexAutoSkipJson, 'w'),
                indent=4,
            )

    ######## SelectAudioStream ###################################################
    # returns (list of audio stream info from ffprobe, position of the selected stream in that list)
    def SelectAudioStream(self):
        audioStreamOnlyIndex = 0
        if audioStreams := (GetAudioStreamsInfo(self.inputVidFileSpec) or {}).get('streams', []):
            if len(audioStreams) > 0:
                if self.audioStreamIdx is None:
                    if len(audioStreams) == 1:
                        if 'index' in audioStreams[0]:
                            self.audioStreamIdx = audioStreams[0]['index']
                        else:
                            raise ValueError(f'Could not determine audio stream index for {self.inputVidFileSpec}')
                    else:
                        raise ValueError(
                            f'Multiple audio streams, specify audio stream index with --audio-stream-index'
                        )
                elif any(stream.get('index', -1) == self.audioStreamIdx for stream in audioStreams):
                    audioStreamOnlyIndex = next(
                        (i for i, stream in enumerate(audioStreams) if stream.get('index', -1) == self.audioStreamIdx),
                        0,
                    )
                else:
                    raise ValueError(f'Audio stream index {self.audioStreamIdx} is invalid for {self.inputVidFileSpec}')
            else:
                raise ValueError(f'No audio streams found in {self.inputVidFileSpec}')
        else:
            raise ValueError(f'Could not determine audio streams in {self.inputVidFileSpec}')
        return audioStreams, audioStreamOnlyIndex

    ######## MultiplexCleanVideo ###################################################
    def MultiplexCleanVideo(self):
        # audio filters for the selected audio stream: an optional downmix followed by the mute
        # sections; neither applies in "subs only" or EDL mode. built as a local list so
        # self.muteTimeList isn't modified.
        audioStreams, audioStreamOnlyIndex = None, 0
        audioFilters = []
        if not self.subsOnly:
            if self.aDownmix:
                # downmixing depends on the channel count of the selected stream, not of any stream
                audioStreams, audioStreamOnlyIndex = self.SelectAudioStream()
                if int(audioStreams[audioStreamOnlyIndex].get('channels', 0)) > 2:
                    audioFilters.append(AUDIO_DOWNMIX_FILTER)
            audioFilters.extend(self.muteTimeList)
        hasAudioFilter = len(audioFilters) > 0

        # if we're don't *have* to generate a new video file, don't
        # we need to generate a video file if any of the following are true:
        # - we were explicitly asked to re-encode
        # - we are hard-coding (burning) subs
        # - we are embedding a subtitle stream
        # - we are filtering audio (downmixing, or not "subs only"/EDL with mute sections)
        if self.reEncodeVideo or self.reEncodeAudio or self.hardCode or self.embedSubs or hasAudioFilter:
            # an empty clean subtitle file (no profanity and no --full-subs) can't be embedded or burned in
            haveCleanSubs = os.path.isfile(self.cleanSubsFileSpec) and (os.path.getsize(self.cleanSubsFileSpec) > 0)

            ffmpegCwd = None
            if self.reEncodeVideo or self.hardCode:
                videoArgs = shlex.split(self.vParams)
                if self.hardCode and haveCleanSubs:
                    # convert to .ass in the temp directory and run ffmpeg from there, so the ass filter only
                    # sees a bare temp file name (letters, digits, underscores) that needs no filtergraph escaping
                    assFd, self.assSubsFileSpec = tempfile.mkstemp(suffix='.ass')
                    os.close(assFd)
                    subConvArgs = [
                        'ffmpeg',
                        '-hide_banner',
                        '-nostats',
                        '-loglevel',
                        'error',
                        '-y',
                        '-i',
                        self.cleanSubsFileSpec,
                        self.assSubsFileSpec,
                    ]
                    subConvResult = RunProcess(subConvArgs)
                    if (subConvResult.returncode == 0) and (os.path.getsize(self.assSubsFileSpec) > 0):
                        ffmpegCwd = os.path.dirname(self.assSubsFileSpec)
                        videoArgs.extend(['-vf', f'ass={os.path.basename(self.assSubsFileSpec)}'])
                    else:
                        print(shlex.join(subConvArgs))
                        print(subConvResult.stderr)
                        raise ValueError(f'Could not process {self.cleanSubsFileSpec}')
                # when encoding, leave out cover art (attached pictures are video streams in some containers)
                videoMap = '0:V'
            else:
                videoArgs = ['-c:v', 'copy']
                videoMap = '0:v'

            if audioStreams is None:
                audioStreams, audioStreamOnlyIndex = self.SelectAudioStream()
            audioUnchangedMapArgs = []
            for i in range(len(audioStreams)):
                if i != audioStreamOnlyIndex:
                    audioUnchangedMapArgs.extend(['-map', f'0:a:{i}'])

            filterScriptFileSpec = None
            if hasAudioFilter:
                filterGraph = f'[0:a:{audioStreamOnlyIndex}]{",".join(audioFilters)}[a{audioStreamOnlyIndex}]'
                if len(filterGraph) > FILTER_COMPLEX_INLINE_MAX:
                    scriptFd, filterScriptFileSpec = tempfile.mkstemp(suffix='.txt')
                    with os.fdopen(scriptFd, 'w', encoding='utf-8') as f:
                        f.write(filterGraph)
                    audioFilterArgs = [FFmpegFilterComplexFileOption(), filterScriptFileSpec]
                else:
                    audioFilterArgs = ['-filter_complex', filterGraph]
                audioMapArgs = ['-map', f'[a{audioStreamOnlyIndex}]']
            else:
                audioFilterArgs = []
                audioMapArgs = ['-map', f'0:a:{audioStreamOnlyIndex}']

            # the selected audio stream is always mapped first, so it is output audio stream 0
            if (
                os.path.splitext(self.inputVidFileSpec)[1].lower()
                != os.path.splitext(self.outputVidFileSpec)[1].lower()
            ):
                # changing containers: a copied audio stream may not be supported by the new
                # container, so encode every audio stream with the audio parameters
                audioCodecArgs = shlex.split(self.aParams)
            elif self.reEncodeAudio or hasAudioFilter:
                # encode the selected stream, pass the rest through untouched
                audioCodecArgs = ['-c:a', 'copy'] + shlex.split(QualifyAudioParams(self.aParams, 0))
            else:
                audioCodecArgs = ['-c:a', 'copy']

            if self.embedSubs and haveCleanSubs:
                outFileExt = os.path.splitext(self.outputVidFileSpec)[1].lower()
                subsInputArgs = ['-i', os.path.abspath(self.cleanSubsFileSpec)]
                subsEmbedArgs = [
                    '-map',
                    '1:s',
                    '-c:s',
                    'mov_text' if outFileExt in ('.mp4', '.m4v', '.mov') else 'srt',
                    '-disposition:s:0',
                    'default',
                    '-metadata:s:s:0',
                    f'language={SplitLanguageIfForced(self.subsLang)[0]}',
                ]
            else:
                subsInputArgs = []
                subsEmbedArgs = ['-sn']

            # file paths are absolute because ffmpeg may run from the temp directory (see burning subs above)
            ffmpegArgs = (
                ['ffmpeg', '-hide_banner', '-nostats', '-loglevel', 'error', '-y']
                + ([] if self.threadsInput is None else ['-threads', str(int(self.threadsInput))])
                + ['-i', os.path.abspath(self.inputVidFileSpec)]
                + subsInputArgs
                + audioFilterArgs
                + ['-map', videoMap]
                + audioMapArgs
                + audioUnchangedMapArgs
                + subsEmbedArgs
                + videoArgs
                + audioCodecArgs
                + ([] if self.threadsEncoding is None else ['-threads', str(int(self.threadsEncoding))])
                + [os.path.abspath(self.outputVidFileSpec)]
            )
            try:
                ffmpegResult = RunProcess(ffmpegArgs, cwd=ffmpegCwd)
            finally:
                if filterScriptFileSpec and os.path.isfile(filterScriptFileSpec):
                    os.remove(filterScriptFileSpec)
            if (ffmpegResult.returncode != 0) or (not os.path.isfile(self.outputVidFileSpec)):
                print(shlex.join(ffmpegArgs))
                print(ffmpegResult.stderr)
                raise ValueError(f'Could not process {self.inputVidFileSpec}')
        else:
            self.unalteredVideo = True


#################################################################################
def RunCleanvid():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        '-s',
        '--subs',
        help='.srt subtitle file (will attempt auto-download if unspecified and not --offline)',
        metavar='<srt>',
    )
    parser.add_argument('-i', '--input', required=True, help='input video file', metavar='<input video>')
    parser.add_argument('-o', '--output', help='output video file', metavar='<output video>')
    parser.add_argument(
        '--plex-auto-skip-json',
        help='custom JSON file for PlexAutoSkip (also implies --subs-only)',
        metavar='<output JSON>',
        dest="plexAutoSkipJson",
    )
    parser.add_argument(
        '--plex-auto-skip-id',
        help='content identifier for PlexAutoSkip (also implies --subs-only)',
        metavar='<content identifier>',
        dest="plexAutoSkipId",
    )
    parser.add_argument('--subs-output', help='output subtitle file', metavar='<output srt>', dest="subsOut")
    parser.add_argument(
        '-w',
        '--swears',
        help='text file containing profanity (with optional mapping)',
        default=os.path.join(__script_location__, 'swears.txt'),
        metavar='<profanity file>',
    )
    parser.add_argument(
        '-l',
        '--lang',
        help=f'language for extracting srt from video file or srt download (default is "{SUBTITLE_DEFAULT_LANG}")',
        default=SUBTITLE_DEFAULT_LANG,
        metavar='<language>',
    )
    parser.add_argument(
        '-p', '--pad', help='pad (seconds) around profanity', metavar='<int>', dest="pad", type=float, default=0.0
    )
    parser.add_argument(
        '-e',
        '--embed-subs',
        help='embed subtitles in resulting video file',
        dest='embedSubs',
        action='store_true',
    )
    parser.add_argument(
        '-f',
        '--full-subs',
        help='include all subtitles in output subtitle file (not just scrubbed)',
        dest='fullSubs',
        action='store_true',
    )
    parser.add_argument(
        '--subs-only',
        help='only operate on subtitles (do not alter audio)',
        dest='subsOnly',
        action='store_true',
    )
    parser.add_argument(
        '--offline',
        help="don't attempt to download subtitles",
        dest='offline',
        action='store_true',
    )
    parser.add_argument(
        '--edl',
        help='generate MPlayer EDL file with mute actions (also implies --subs-only)',
        dest='edl',
        action='store_true',
    )
    parser.add_argument(
        '--json',
        help='generate JSON file with muted subtitles and their contents',
        dest='json',
        action='store_true',
    )
    parser.add_argument('--re-encode-video', help='Re-encode video', dest='reEncodeVideo', action='store_true')
    parser.add_argument('--re-encode-audio', help='Re-encode audio', dest='reEncodeAudio', action='store_true')
    parser.add_argument(
        '-b', '--burn', help='Hard-coded subtitles (implies re-encode)', dest='hardCode', action='store_true'
    )
    parser.add_argument(
        '-v',
        '--video-params',
        help='Video parameters for ffmpeg (only if re-encoding)',
        dest='vParams',
        default=VIDEO_DEFAULT_PARAMS,
    )
    parser.add_argument(
        '-a', '--audio-params', help='Audio parameters for ffmpeg', dest='aParams', default=AUDIO_DEFAULT_PARAMS
    )
    parser.add_argument(
        '-d', '--downmix', help='Downmix to stereo (if not already stereo)', dest='aDownmix', action='store_true'
    )
    parser.add_argument(
        '--audio-stream-index',
        help='Index of audio stream to process',
        metavar='<int>',
        dest="audioStreamIdx",
        type=int,
        default=None,
    )
    parser.add_argument(
        '--audio-stream-list',
        help='Show list of audio streams (to get index for --audio-stream-index)',
        action='store_true',
        dest="audioStreamIdxList",
    )
    parser.add_argument(
        '--threads-input',
        help='ffmpeg global options -threads value',
        metavar='<int>',
        dest="threadsInput",
        type=int,
        default=None,
    )
    parser.add_argument(
        '--threads-encoding',
        help='ffmpeg encoding options -threads value',
        metavar='<int>',
        dest="threadsEncoding",
        type=int,
        default=None,
    )
    parser.add_argument(
        '--threads',
        help='ffmpeg -threads value (for both global options and encoding)',
        metavar='<int>',
        dest="threads",
        type=int,
        default=None,
    )
    parser.set_defaults(
        audioStreamIdxList=False,
        edl=False,
        embedSubs=False,
        fullSubs=False,
        hardCode=False,
        offline=False,
        reEncodeAudio=False,
        reEncodeVideo=False,
        subsOnly=False,
    )
    args = parser.parse_args()

    if args.audioStreamIdxList:
        audioStreamsInfo = GetAudioStreamsInfo(args.input)
        # e.g.:
        #   1: aac, 44100 Hz, stereo, eng
        #   3: opus, 48000 Hz, stereo, jpn
        print(
            '\n'.join(
                [
                    f"{x['index']}: {x.get('codec_name', 'unknown codec')}, {x.get('sample_rate', 'unknown')} Hz, {x.get('channel_layout', 'unknown channel layout')}, {x.get('tags', {}).get('language', 'unknown language')}"
                    for x in (audioStreamsInfo or {}).get("streams", [])
                ]
            )
        )

    else:
        inFile = args.input
        outFile = args.output
        subsFile = args.subs
        lang = args.lang
        plexFile = args.plexAutoSkipJson
        if inFile:
            inFileParts = os.path.splitext(inFile)
            if not outFile:
                outFile = inFileParts[0] + "_clean" + inFileParts[1]
            if not subsFile:
                subsFile = GetSubtitles(inFile, lang, args.offline)
            if args.plexAutoSkipId and not plexFile:
                plexFile = inFileParts[0] + "_PlexAutoSkip_clean.json"

        if plexFile and not args.plexAutoSkipId:
            raise ValueError(
                f'Content ID must be specified if creating a PlexAutoSkip JSON file (https://github.com/mdhiggins/PlexAutoSkip/wiki/Identifiers)'
            )

        cleaner = VidCleaner(
            inFile,
            subsFile,
            outFile,
            args.subsOut,
            args.swears,
            args.pad,
            args.embedSubs,
            args.fullSubs,
            args.subsOnly,
            args.edl,
            args.json,
            lang,
            args.reEncodeVideo,
            args.reEncodeAudio,
            args.hardCode,
            args.vParams,
            args.audioStreamIdx,
            args.aParams,
            args.aDownmix,
            args.threadsInput if args.threadsInput is not None else args.threads,
            args.threadsEncoding if args.threadsEncoding is not None else args.threads,
            plexFile,
            args.plexAutoSkipId,
        )
        cleaner.CreateCleanSubAndMuteList()
        cleaner.MultiplexCleanVideo()


#################################################################################
if __name__ == '__main__':
    RunCleanvid()

#################################################################################
