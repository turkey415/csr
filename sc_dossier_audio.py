"""Fork add-on: soundtrack for a dossier cut (drone bed + UI sounds from the page's event list,
plus the narration for the narrated cut), muxed onto the recorded video. Needs numpy and ffmpeg.
Called by sc_dossier; same sound as ~/sc-dossier/mix_audio.py."""
import json
import os
import shutil
import subprocess

SR = 48000


def mix(PROF, cut):
    import numpy as np
    FF = shutil.which("ffmpeg")
    FP = shutil.which("ffprobe") or FF.replace("ffmpeg", "ffprobe")

    vid = os.path.join(PROF, 'out', f'{cut}_video.mp4')
    dur = float(subprocess.check_output([FP, '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', vid]))
    n = int(dur * SR) + SR
    L = np.zeros(n); R = np.zeros(n)
    rng = np.random.default_rng(415)
    t_all = np.arange(n) / SR

    def add(sig, t0, gain=1.0, pan=0.0):
        i = int(t0 * SR)
        if i >= n: return
        sig = sig[: n - i] * gain
        L[i:i + len(sig)] += sig * (1 - max(pan, 0))
        R[i:i + len(sig)] += sig * (1 + min(pan, 0))

    def env(nn, a=0.002, r=0.05):
        t = np.arange(nn) / SR
        return np.minimum(1, t / a) * np.exp(-t / r)

    def tone(f, d, a=0.003, r=0.08, harm=0.3):
        t = np.arange(int(d * SR)) / SR
        return (np.sin(2 * np.pi * f * t) + harm * np.sin(4 * np.pi * f * t)) * env(len(t), a, r)

    def click(f=3200, d=0.025):
        t = np.arange(int(d * SR)) / SR
        return (np.sin(2 * np.pi * f * t) * 0.6 + rng.standard_normal(len(t)) * 0.4) * env(len(t), 0.0005, 0.006)

    def sweep(f0, f1, d, g=1.0):
        t = np.arange(int(d * SR)) / SR
        ph = 2 * np.pi * np.cumsum(np.linspace(f0, f1, len(t))) / SR
        e = np.sin(np.pi * np.clip(t / d, 0, 1)) ** 2
        return np.sin(ph) * e * g

    # --- drone bed ---
    lfo = 0.5 + 0.5 * np.sin(2 * np.pi * 0.07 * t_all)
    bed = (np.sin(2 * np.pi * 55 * t_all) * 0.5 + np.sin(2 * np.pi * 82.4 * t_all + 1) * 0.3
           + np.sin(2 * np.pi * 110.3 * t_all) * 0.12 * lfo + np.sin(2 * np.pi * 164.8 * t_all) * 0.05 * (1 - lfo))
    hiss = np.convolve(rng.standard_normal(n), np.ones(24) / 24, mode='same') * 0.05
    fade = np.clip(t_all / 2.5, 0, 1) * np.clip((dur - 0.3 - t_all) / 2.0, 0, 1)
    bedg = 0.10 if cut == 'narrated' else (0.11 if cut == 'short' else 0.14)
    L += (bed + hiss) * fade * bedg
    R += (bed * 0.97 + np.roll(hiss, 900)) * fade * bedg

    # --- UI events from the page ---
    ev = json.load(open(os.path.join(PROF, 'out', f'{cut}_video.events.json')))
    seen = set()
    ui = 0.55 if cut == 'narrated' else 0.8
    for e in ev:
        t0, kind = e[0], e[1]
        d = e[2] if len(e) > 2 else 0
        key = (round(t0, 3), kind)
        if key in seen or t0 > dur: continue
        seen.add(key)
        if kind in ('type', 'big', 'ok'):
            step = 1 / 16 if kind != 'big' else 1 / 7
            k = 0
            while k * step < d:
                f = (2600 if kind != 'big' else 1400) * (1 + rng.uniform(-.15, .15))
                add(click(f), t0 + k * step, 0.10 * ui if kind != 'big' else 0.22 * ui, rng.uniform(-.3, .3))
                k += 1
            if kind == 'ok':
                add(tone(1320, .25, r=.08), t0 + d, .12 * ui); add(tone(1760, .3, r=.1), t0 + d + .09, .10 * ui)
        elif kind == 'sweep':
            add(sweep(300, 1200, .85, .10 * ui), t0)
        elif kind == 'grant':
            for i, f in enumerate((880, 1175, 1760)):
                add(tone(f, .5, r=.15), t0 + i * .08, .13 * ui)
        elif kind == 'box':
            add(sweep(180, 520, .32, .12 * ui), t0, pan=rng.uniform(-.4, .4)); add(tone(990, .15, r=.04), t0 + .25, .07 * ui)
        elif kind == 'scan':
            t = np.arange(int(d * SR)) / SR
            s = np.sin(2 * np.pi * (240 + 60 * np.sin(2 * np.pi * 9 * t)) * t) * np.sin(np.pi * t / d) ** 2
            add(s, t0, .07 * ui)
        elif kind == 'count':
            k = 0
            while k * 0.045 < d:
                add(click(4200 + 900 * rng.random(), .012), t0 + k * 0.045, .06 * ui * (1 - k * 0.045 / d), rng.uniform(-.5, .5)); k += 1
            add(tone(1480, .2, r=.06), t0 + d, .06 * ui)
        elif kind == 'row':
            add(tone(660, .18, r=.05), t0, .09 * ui); add(tone(990, .18, r=.05), t0 + .07, .06 * ui)
        elif kind == 'draw':
            add(sweep(400, 900, d, .045 * ui), t0)
        elif kind == 'power':      # CRT switching on: thump + rising whine
            t = np.arange(int(.5 * SR)) / SR
            add(np.sin(2 * np.pi * (60 * np.exp(-t * 10) + 30) * t) * np.exp(-t * 8), t0, .5 * ui)
            add(sweep(200, 9000, .45, .05 * ui), t0)
        elif kind == 'static':     # radio static that clears as the signal locks
            m = int(d * SR)
            nz = rng.standard_normal(m)
            nz = nz - np.convolve(nz, np.ones(6) / 6, mode='same')        # hiss: high-passed noise
            crackle = (rng.random(m) > .9993) * rng.standard_normal(m) * 6
            tt = np.arange(m) / SR
            envs = np.minimum(1, tt / .05) * np.clip(1 - (tt - (d - .7)) / .7, .12, 1)
            add((nz * .5 + crackle) * envs, t0, .22 * ui, 0)
        elif kind == 'blip':
            add(tone(900 + 160 * d, .09, r=.03), t0, .10 * ui)
        elif kind == 'lock':
            add(tone(1175, .2, r=.07), t0, .14 * ui); add(tone(1568, .35, r=.12), t0 + .1, .12 * ui)
        elif kind == 'stamp':
            t = np.arange(int(.6 * SR)) / SR
            thump = np.sin(2 * np.pi * (70 * np.exp(-t * 6) + 40) * t) * np.exp(-t * 7)
            add(thump, t0, .9 * ui); add(rng.standard_normal(int(.08 * SR)) * env(int(.08 * SR), .001, .02), t0, .3 * ui)

    # --- narration ---
    if cut == 'narrated':
        NAR = json.load(open(os.path.join(PROF, 'narration.json')))
        voice = np.frombuffer(subprocess.check_output([FF, '-v', 'error', '-i', os.path.join(PROF, os.path.basename(NAR['file'])), '-ac', '1', '-ar', str(SR),
            '-af', 'highpass=f=90,equalizer=f=3000:t=q:w=1:g=2', '-f', 'f32le', '-']), dtype=np.float32).astype(float)
        # clip [start,end) in the generated read -> where it lands in the cut
        LINES = NAR['lines']
        for a, b, at in LINES:
            seg = voice[int(a * SR):int(b * SR)].copy()
            f = int(.02 * SR); seg[:f] *= np.linspace(0, 1, f); seg[-f:] *= np.linspace(1, 0, f)
            add(seg, at, 0.9)

    mix = np.stack([L, R], 1)[: int(dur * SR)]
    pk = np.abs(mix).max()
    mix = mix / pk * 0.89
    pcm = (mix * 32767).astype('<i2').tobytes()
    out = os.path.join(PROF, 'out', f'dossier_{cut}.mp4')
    subprocess.run([FF, '-v', 'error', '-y', '-i', vid, '-f', 's16le', '-ar', str(SR), '-ac', '2', '-i', '-',
                    '-map', '0:v', '-map', '1:a', '-c:v', 'copy', '-af', 'loudnorm=I=-16:TP=-1.5:LRA=11', '-ar', '48000', '-c:a', 'aac', '-b:a', '192k', '-shortest', '-movflags', '+faststart', out],
                   input=pcm, check=True)
    if cut == 'short':          # video-only copy, for putting your own music under it
        subprocess.run([FF, '-v', 'error', '-y', '-i', vid, '-c:v', 'copy', '-an', '-movflags', '+faststart',
                        os.path.join(PROF, 'out', 'dossier_short_noaudio.mp4')], check=True)
    return out
