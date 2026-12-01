#!/usr/bin/env python3
"""Render a 16:9 long-form editorial video from authorized local footage and voiceover.
Usage: python scripts/render_long_video.py manifest.json output.mp4
Manifest: {"authorized":true,"voice":["part1.mp3","part2.mp3"],"clips":[{"file":"a.mp4","start":0,"duration":5}], "subtitles":"captions.srt"}
Provide sufficiently many editorial clips to cover the full narration; no automatic looping.
All inputs are local paths; no credentials, remote media or binaries are committed.
"""
import argparse, json, subprocess, tempfile
from pathlib import Path

def cmd(*args):
    subprocess.run([str(a) for a in args], check=True)

def duration(p):
    return float(subprocess.check_output(["ffprobe","-v","error","-show_entries","format=duration","-of","default=noprint_wrappers=1:nokey=1",str(p)],text=True))

def render(manifest, output):
    m=json.loads(manifest.read_text(encoding="utf8"))
    if m.get("authorized") is not True:
        raise ValueError("Confirm rights to all source footage before processing.")
    root=manifest.resolve().parent
    def local(p):
        q=(root/p).resolve()
        if not q.is_file(): raise FileNotFoundError(q)
        return q
    voices=[local(p) for p in m["voice"]]
    if not voices or not m["clips"]: raise ValueError("Voiceover and footage are required")
    with tempfile.TemporaryDirectory(prefix="vicescope-long-") as td:
        work=Path(td)
        wavs=[]
        for i,p in enumerate(voices):
            q=work/f"voice{i:03}.wav"
            cmd("ffmpeg","-v","error","-y","-i",p,"-vn","-ac","2","-ar","48000","-c:a","pcm_s16le",q); wavs.append(q)
        def concat_list(paths,name):
            q=work/name
            q.write_text("".join("file '"+str(p)+"'\n" for p in paths),encoding="utf8")
            return q
        voice=work/"voice.wav"
        cmd("ffmpeg","-v","error","-y","-f","concat","-safe","0","-i",concat_list(wavs,"voice.txt"),"-c:a","copy",voice)
        need=duration(voice)
        segments=[]; covered=0
        for i,c in enumerate(m["clips"]):
            if covered>=need: break
            src=local(c["file"]); start=float(c.get("start",0)); length=min(float(c["duration"]),need-covered)
            if start<0 or length<=0 or start+length>duration(src)+0.05:
                raise ValueError(f"Invalid clip boundaries at {i}")
            q=work/f"clip{i:04}.mp4"
            cmd("ffmpeg","-v","error","-y","-ss",start,"-i",src,"-t",length,"-an","-vf","scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p","-c:v","libx264","-preset","fast","-crf","20",q)
            covered+=duration(q); segments.append(q)
        if covered<need-0.1: raise ValueError(f"Footage covers {covered:.2f}s, narration requires {need:.2f}s")
        base=work/"montage.mp4"
        cmd("ffmpeg","-v","error","-y","-f","concat","-safe","0","-i",concat_list(segments,"clips.txt"),"-c","copy",base)
        args=["ffmpeg","-v","error","-y","-i",base,"-i",voice,"-map","0:v:0","-map","1:a:0"]
        if m.get("subtitles"):
            import shutil
            sub=work/"captions.srt"; shutil.copyfile(local(m["subtitles"]),sub)
            args += ["-vf",f"subtitles={sub}:force_style='FontName=DejaVu Sans,FontSize=20,Outline=2,Alignment=2,MarginV=32'","-c:v","libx264","-preset","fast","-crf","20"]
        else: args += ["-c:v","copy"]
        args += ["-af","loudnorm=I=-16:TP=-1.5:LRA=11","-c:a","aac","-b:a","192k","-t",str(need),"-movflags","+faststart",str(output.resolve())]
        cmd(*args)
        print(f"Rendered {output}: {duration(output):.2f} seconds")

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("manifest",type=Path);p.add_argument("output",type=Path)
    a=p.parse_args();render(a.manifest,a.output)
