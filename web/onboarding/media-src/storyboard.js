/*
 * The welcome-zone explainer: a silent animation of about 37 seconds on a 1280x720 canvas.
 *
 * Every frame is a pure function of the time t (renderAt), so record_video.py can drive it
 * from real elapsed time while MediaRecorder captures the canvas, and the poster is simply
 * renderAt(0). Open storyboard.html to preview it.
 *
 * Brand: docs/design/rudi-brand.md; colour values are the tokens of web/brand/rudi-brand.css.
 * Fonts, logo and mascot come from web/brand/: no third-party requests.
 */
"use strict";

(() => {
  const W = 1280;
  const H = 720;
  const MARGIN = 120;
  const DISPLAY = "Manrope";
  const BODY = "DM Sans";

  // Tokens of web/brand/rudi-brand.css; never a colour of our own.
  const C = {
    ivory: "#f8f5ec",
    paper: "#fffcf5",
    petrol: "#244a4c",
    inkMuted: "#48615f",
    butter: "#e6cf79",
    wash: "#fbf2d5",
    line: "#c2d5d6",
    fieldBorder: "#5e8a8d",
  };

  // On-screen text, keyed by language (CLAUDE.md §3). A headline is a list of lines; a line is
  // a list of pieces, and the piece {under: "..."} sits on the butter stroke.
  const STRINGS = {
    en: {
      welcome: [["Welcome to"], [{ under: "Rudi." }]],
      welcomeLead: "From today to launch day.",
      road: [["Your road to ", { under: "launch." }]],
      stations: [
        { title: "Your choices", line: "About 10 minutes, right here." },
        { title: "We check them", line: "Within two working days." },
        { title: "Rudi trains", line: "One to two weeks in our Training Arena." },
        { title: "Your test week", line: "You and your team try Rudi first." },
        { title: "Launch", line: "On a day we pick together." },
      ],
      promise: [["Nothing goes live until"], ["you’ve tried Rudi ", { under: "yourself." }]],
      begin: [["Let’s ", { under: "begin." }]],
    },
  };
  const lang = new URLSearchParams(location.search).get("lang") || "en";
  const S = STRINGS[lang] || STRINGS.en;

  // Line icons in the Lucide style: a 24-unit grid, stroke 2, round caps and joins.
  const ICONS = [
    // Your choices: three sliders.
    "M4 6h9M17 6h3M13 6a2 2 0 1 0 4 0a2 2 0 1 0-4 0" +
      "M4 12h3M11 12h9M7 12a2 2 0 1 0 4 0a2 2 0 1 0-4 0" +
      "M4 18h11M19 18h1M15 18a2 2 0 1 0 4 0a2 2 0 1 0-4 0",
    // We check them: a clipboard with a tick.
    "M8 4H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V6a2 2 0 0 0-2-2h-2" +
      "M9 2h6a1 1 0 0 1 1 1v2a1 1 0 0 1-1 1H9a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1Z" +
      "M9 14l2 2 4-4",
    // Rudi trains: a dumbbell.
    "M7.5 12h9" +
      "M5.5 6h1a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1h-1a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1Z" +
      "M17.5 6h1a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1h-1a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1Z" +
      "M4.5 9H3a1 1 0 0 0-1 1v4a1 1 0 0 0 1 1h1.5" +
      "M19.5 9H21a1 1 0 0 1 1 1v4a1 1 0 0 1-1 1h-1.5",
    // Your test week: a calendar with a tick.
    "M8 2v4M16 2v4" +
      "M5 4h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2Z" +
      "M3 10h18M9 16l2 2 4-4",
    // Launch: a rocket.
    "M12 2.5c2.8 2 4.2 5.2 4.2 9.2 0 1.6-.2 3-.6 4.3H8.4c-.4-1.3-.6-2.7-.6-4.3 0-4 1.4-7.2 4.2-9.2Z" +
      "M13.8 10a1.8 1.8 0 1 1-3.6 0a1.8 1.8 0 1 1 3.6 0Z" +
      "M8.1 12.5 5.5 15v3.5l2.6-1.3M15.9 12.5l2.6 2.5v3.5l-2.6-1.3" +
      "M10.5 18.5 12 21.5l1.5-3",
  ].map((d) => new Path2D(d));

  // The timeline, in seconds. Each station holds about four seconds of reading time.
  const STATION_FIRST = 7.2;
  const STATION_STEP = 4.4;
  const activeAt = (i) => STATION_FIRST + STATION_STEP * i;
  const TL = {
    s1End: 5.0,
    s2End: activeAt(4) + STATION_STEP + 0.4, // 29.6
    s3aEnd: 34.0,
    end: 37.0, // the last frame; the recorder holds it a little longer
  };

  // Easing and timing helpers.
  const clamp01 = (v) => Math.max(0, Math.min(1, v));
  const prog = (t, start, dur) => clamp01((t - start) / dur);
  const easeOut = (p) => 1 - Math.pow(1 - p, 3);
  const easeInOut = (p) => (p < 0.5 ? 4 * p * p * p : 1 - Math.pow(-2 * p + 2, 3) / 2);
  const lerp = (a, b, p) => a + (b - a) * p;
  const fadeIn = (t, start, dur = 0.4) => easeOut(prog(t, start, dur));

  const canvas = document.getElementById("stage");
  const ctx = canvas.getContext("2d", { alpha: false });
  const img = { logo: new Image(), mascot: new Image() };

  // ------------------------------------------------------------------------ drawing kit
  function setFont(family, weight, size, trackingEm = 0) {
    ctx.font = `${weight} ${size}px "${family}", system-ui, sans-serif`;
    ctx.letterSpacing = `${(trackingEm * size).toFixed(2)}px`;
    ctx.textAlign = "left";
    ctx.textBaseline = "alphabetic";
  }

  const pieceText = (piece) => (typeof piece === "string" ? piece : piece.under);

  // The .r-under mark: a flat butter ellipse behind the phrase, 104% wide, rotated -3deg,
  // drawn from left to right while p runs from 0 to 1.
  function drawUnder(x, width, baseline, size, p) {
    if (p <= 0) return;
    const h = Math.max(10, size * 0.16);
    const rx = (width * 1.04) / 2;
    const ry = h / 2;
    ctx.save();
    ctx.translate(x + width / 2, baseline + size * 0.14);
    ctx.rotate((-3 * Math.PI) / 180);
    ctx.beginPath();
    ctx.rect(-rx - 2, -ry - 2, (2 * rx + 4) * p, 2 * ry + 4);
    ctx.clip();
    ctx.beginPath();
    ctx.ellipse(0, 0, rx, ry, 0, 0, Math.PI * 2);
    ctx.fillStyle = C.butter;
    ctx.fill();
    ctx.restore();
  }

  // A Manrope 500 headline, left-aligned, each line fading and rising in on its own.
  function drawHeadline(lines, o) {
    setFont(DISPLAY, 500, o.size, o.tracking ?? -0.045);
    lines.forEach((pieces, i) => {
      const a = o.appear ? o.appear[i] : 1;
      if (a <= 0) return;
      const y = o.y + i * o.size * (o.lineHeight ?? 1.13) + (1 - a) * 18;
      ctx.save();
      ctx.globalAlpha *= a;
      let cursor = o.x;
      for (const piece of pieces) {
        const w = ctx.measureText(pieceText(piece)).width;
        if (typeof piece !== "string") drawUnder(cursor, w, y, o.size, o.under ?? 1);
        cursor += w;
      }
      ctx.fillStyle = C.petrol;
      ctx.fillText(pieces.map(pieceText).join(""), o.x, y);
      ctx.restore();
    });
  }

  function drawText(text, x, y, o) {
    setFont(BODY, o.weight ?? 400, o.size);
    ctx.textAlign = o.align ?? "left";
    ctx.fillStyle = o.color ?? C.petrol;
    ctx.fillText(text, x, y);
  }

  function drawLogo(x, y, width, alpha = 1) {
    ctx.save();
    ctx.globalAlpha *= alpha;
    ctx.drawImage(img.logo, x, y, width, (width * img.logo.naturalHeight) / img.logo.naturalWidth);
    ctx.restore();
  }

  // The mascot as on the site (.r-mascot): a paper circle, the image tilted -7deg.
  function drawMascot(cx, cy, box, o = {}) {
    ctx.save();
    ctx.globalAlpha *= o.alpha ?? 1;
    ctx.fillStyle = C.paper;
    ctx.beginPath();
    ctx.arc(cx, cy, box * 0.44, 0, Math.PI * 2);
    ctx.fill();
    ctx.translate(cx, cy + (o.dy ?? 0));
    ctx.rotate((-7 * Math.PI) / 180);
    ctx.drawImage(img.mascot, -box / 2, -box / 2, box, box);
    ctx.restore();
  }

  // One gentle hop: up and back down, once.
  const hop = (t, start, height = 22, dur = 0.6) => -Math.sin(prog(t, start, dur) * Math.PI) * height;

  function drawIcon(path, cx, cy, size, color) {
    const s = size / 24;
    ctx.save();
    ctx.translate(cx - size / 2, cy - size / 2);
    ctx.scale(s, s);
    ctx.lineWidth = 2;
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    ctx.strokeStyle = color;
    ctx.stroke(path);
    ctx.restore();
  }

  // ------------------------------------------------------------- scene 1: the welcome
  const HERO = { mascotX: 935, mascotY: 380, mascotBox: 500 };

  function sceneWelcome(t) {
    drawLogo(MARGIN, 76, 150);
    drawHeadline(S.welcome, { x: MARGIN, y: 330, size: 108 });
    drawText(S.welcomeLead, MARGIN, 528, { size: 36, color: C.inkMuted });
    drawMascot(HERO.mascotX, HERO.mascotY, HERO.mascotBox, { dy: hop(t, 1.2) });
  }

  // ------------------------------------------------------------ scene 2: the road
  const ROAD = { y: 384, x0: 170, x1: 1110, iconY: 304, labelY: 456, cardTop: 506, cardH: 100 };
  const stationX = (i) => lerp(ROAD.x0, ROAD.x1, i / 4);
  const CARD = { size: 34, pad: 40 };

  // How far the road has been travelled, as an x position.
  function travelledX(t) {
    let x = ROAD.x0;
    for (let i = 1; i < 5; i++) {
      x = lerp(x, stationX(i), easeInOut(prog(t, activeAt(i), 0.6)));
    }
    return x;
  }

  function sceneRoad(t) {
    const s = 5.0; // scene start
    drawHeadline(S.road, {
      x: MARGIN,
      y: 186,
      size: 68,
      appear: [fadeIn(t, s + 0.1)],
      under: easeInOut(prog(t, s + 0.6, 0.6)),
    });

    // The road: a quiet track drawn once, then petrol where we have been.
    const drawn = easeInOut(prog(t, s + 0.6, 1.0));
    ctx.save();
    ctx.lineCap = "round";
    ctx.lineWidth = 4;
    if (drawn > 0) {
      ctx.strokeStyle = C.line;
      ctx.beginPath();
      ctx.moveTo(ROAD.x0, ROAD.y);
      ctx.lineTo(lerp(ROAD.x0, ROAD.x1, drawn), ROAD.y);
      ctx.stroke();
    }
    const tx = travelledX(t);
    if (tx > ROAD.x0 + 1) {
      ctx.strokeStyle = C.petrol;
      ctx.beginPath();
      ctx.moveTo(ROAD.x0, ROAD.y);
      ctx.lineTo(tx, ROAD.y);
      ctx.stroke();
    }
    ctx.restore();

    S.stations.forEach((st, i) => drawStation(t, i, st, s));
    drawCard(t);
  }

  function drawStation(t, i, st, s) {
    const appear = fadeIn(t, s + 0.9 + i * 0.2);
    if (appear <= 0) return;
    const x = stationX(i);
    const arrive = activeAt(i) + (i > 0 ? 0.45 : 0);
    const active = fadeIn(t, arrive, 0.35);
    const done = i < 4 ? fadeIn(t, activeAt(i + 1), 0.35) : 0;
    const lit = active * (1 - done);

    ctx.save();
    ctx.globalAlpha *= appear;
    const rise = (1 - appear) * 12;

    // Icon above the road: muted until Rudi gets there, then petrol, lifted while current.
    const iy = ROAD.iconY + rise - 6 * lit;
    drawIcon(ICONS[i], x, iy, 44, C.inkMuted);
    if (active > 0) {
      ctx.save();
      ctx.globalAlpha *= active;
      ctx.fillStyle = C.ivory; // cover the muted icon so the colours do not mix
      ctx.fillRect(x - 30, iy - 30, 60, 60);
      drawIcon(ICONS[i], x, iy, 44, C.petrol);
      ctx.restore();
    }

    // The numbered dot: paper (to come), butter (now), petrol (done).
    const r = 26 * (1 + 0.12 * lit);
    const dot = (fill, stroke, numColor) => {
      ctx.beginPath();
      ctx.arc(x, ROAD.y + rise, r, 0, Math.PI * 2);
      ctx.fillStyle = fill;
      ctx.fill();
      ctx.lineWidth = 2.5;
      ctx.strokeStyle = stroke;
      ctx.stroke();
      setFont(BODY, 600, 28);
      ctx.textAlign = "center";
      ctx.fillStyle = numColor;
      ctx.fillText(String(i + 1), x, ROAD.y + rise + 10);
    };
    dot(C.paper, C.fieldBorder, C.inkMuted);
    if (active > 0) {
      ctx.save();
      ctx.globalAlpha *= active;
      dot(C.butter, C.petrol, C.petrol);
      ctx.restore();
    }
    if (done > 0) {
      ctx.save();
      ctx.globalAlpha *= done;
      dot(C.petrol, C.petrol, C.ivory);
      ctx.restore();
    }

    // The station's name below the road.
    const ly = ROAD.labelY + rise;
    ctx.save();
    ctx.globalAlpha *= 1 - active;
    drawText(st.title, x, ly, { size: 28, weight: 500, color: C.inkMuted, align: "center" });
    ctx.restore();
    if (active > 0) {
      ctx.save();
      ctx.globalAlpha *= active;
      drawText(st.title, x, ly, { size: 28, weight: 600, color: C.petrol, align: "center" });
      ctx.restore();
    }
    ctx.restore();
  }

  // The card under the road says what the current station means; it travels with Rudi.
  function cardBox(i) {
    setFont(BODY, 400, CARD.size);
    const w = ctx.measureText(S.stations[i].line).width + 2 * CARD.pad;
    return { cx: stationX(i), w };
  }

  function drawCard(t) {
    const appear = fadeIn(t, activeAt(0) + 0.2);
    if (appear <= 0) return;
    let cur = 0;
    for (let i = 1; i < 5; i++) if (t >= activeAt(i)) cur = i;
    const move = cur > 0 ? easeInOut(prog(t, activeAt(cur), 0.6)) : 1;
    const from = cardBox(Math.max(0, cur - 1));
    const to = cardBox(cur);
    const sx = lerp(from.cx, to.cx, move);
    const w = lerp(from.w, to.w, move);
    const left = Math.max(MARGIN - 40, Math.min(W - MARGIN + 40 - w, sx - w / 2));
    const top = ROAD.cardTop + (1 - appear) * 14;
    const h = ROAD.cardH;

    ctx.save();
    ctx.globalAlpha *= appear;
    ctx.fillStyle = C.wash;
    ctx.beginPath();
    ctx.roundRect(left, top, w, h, 20);
    ctx.fill();
    // A small notch pointing up at the current station.
    const nx = Math.max(left + 28, Math.min(left + w - 28, sx));
    ctx.beginPath();
    ctx.moveTo(nx - 14, top + 1);
    ctx.lineTo(nx, top - 13);
    ctx.lineTo(nx + 14, top + 1);
    ctx.closePath();
    ctx.fill();

    ctx.beginPath();
    ctx.roundRect(left, top, w, h, 20);
    ctx.clip();
    const baseline = top + h / 2 + CARD.size * 0.34;
    const cx = left + w / 2;
    if (cur > 0 && move < 1) {
      ctx.save();
      ctx.globalAlpha *= 1 - easeOut(prog(t, activeAt(cur), 0.2));
      drawText(S.stations[cur - 1].line, cx, baseline, { size: CARD.size, align: "center" });
      ctx.restore();
    }
    ctx.globalAlpha *= cur > 0 ? easeOut(prog(t, activeAt(cur) + 0.3, 0.3)) : 1;
    drawText(S.stations[cur].line, cx, baseline, { size: CARD.size, align: "center" });
    ctx.restore();
  }

  // ------------------------------------------------------------ scene 3a: the promise
  // The section's icon in petrol on a butter circle, as .r-icon-badge.
  function drawBadge(icon, cx, cy, radius, alpha) {
    ctx.save();
    ctx.globalAlpha *= alpha;
    ctx.fillStyle = C.butter;
    ctx.beginPath();
    ctx.arc(cx, cy, radius, 0, Math.PI * 2);
    ctx.fill();
    drawIcon(icon, cx, cy, radius * 0.92, C.petrol);
    ctx.restore();
  }

  function scenePromise(t) {
    const s = TL.s2End;
    const badge = fadeIn(t, s + 0.05);
    drawBadge(ICONS[3], MARGIN + 40, 232 + (1 - badge) * 12, 40, badge);
    drawHeadline(S.promise, {
      x: MARGIN,
      y: 366,
      size: 76,
      appear: [fadeIn(t, s + 0.1), fadeIn(t, s + 0.25)],
      under: easeInOut(prog(t, s + 0.9, 0.6)),
    });
  }

  // ------------------------------------------------------------- scene 3b: let's begin
  function sceneBegin(t) {
    const s = TL.s3aEnd;
    drawLogo(MARGIN, 76, 150, fadeIn(t, s + 0.1));
    const m = fadeIn(t, s + 0.2, 0.5);
    drawMascot(HERO.mascotX, HERO.mascotY, HERO.mascotBox, {
      alpha: m,
      dy: (1 - m) * 40 + hop(t, s + 1.3),
    });
    drawHeadline(S.begin, {
      x: MARGIN,
      y: 410,
      size: 120,
      appear: [fadeIn(t, s + 0.3)],
      under: easeInOut(prog(t, s + 0.9, 0.6)),
    });
  }

  // ------------------------------------------------------------------------- frames
  // A scene fades out and lifts slightly during its last 0.4 s.
  function withExit(t, end, draw) {
    const out = easeOut(prog(t, end - 0.4, 0.4));
    if (out >= 1) return;
    ctx.save();
    ctx.globalAlpha = 1 - out;
    ctx.translate(0, -12 * out);
    draw(t);
    ctx.restore();
  }

  function renderAt(t) {
    ctx.save();
    ctx.globalAlpha = 1;
    ctx.fillStyle = C.ivory;
    ctx.fillRect(0, 0, W, H);
    if (t < TL.s1End) withExit(t, TL.s1End, sceneWelcome);
    else if (t < TL.s2End) withExit(t, TL.s2End, sceneRoad);
    else if (t < TL.s3aEnd) withExit(t, TL.s3aEnd, scenePromise);
    else sceneBegin(t);
    ctx.restore();
  }

  // ------------------------------------------------------------------- loading
  async function loadFonts() {
    const fonts = [
      [DISPLAY, "manrope-latin.woff2", "400 800"],
      [BODY, "dm-sans-latin.woff2", "400 700"],
    ];
    await Promise.all(
      fonts.map(async ([family, file, weight]) => {
        const url = new URL(`../../brand/fonts/${file}`, document.baseURI).href;
        const face = new FontFace(family, `url("${url}") format("woff2")`, { weight });
        await face.load();
        document.fonts.add(face);
      }),
    );
  }

  function loadImage(image, file) {
    const url = new URL(`../../brand/assets/${file}`, document.baseURI).href;
    return new Promise((resolve, reject) => {
      image.onload = () => resolve();
      image.onerror = () => reject(new Error(`Cannot load ${url}`));
      image.src = url;
    });
  }

  const loadImages = () => Promise.all([loadImage(img.logo, "rudi-logo.png"), loadImage(img.mascot, "rudi-mascot.png")]);

  const ready = Promise.all([loadFonts(), loadImages()]).then(() => {
    renderAt(0);
    return true;
  });

  // ---------------------------------------------------------------- playing, recording
  function playOnce(onFrame) {
    return new Promise((resolve) => {
      const t0 = performance.now();
      const frame = () => {
        const t = (performance.now() - t0) / 1000;
        renderAt(Math.min(t, TL.end));
        if (onFrame) onFrame(t);
        if (t < TL.end) requestAnimationFrame(frame);
        else resolve();
      };
      requestAnimationFrame(frame);
    });
  }

  let recorded = null;

  // Records one real-time run of the animation. The timeline follows performance.now(), so the
  // video keeps the right speed even when a frame is dropped.
  async function record({ mimeType, videoBitsPerSecond = 1200000, keyframeMs = 2000, holdSeconds = 0.5 }) {
    await ready;
    if (!MediaRecorder.isTypeSupported(mimeType)) throw new Error(`Cannot record ${mimeType}`);
    const stream = canvas.captureStream(30);
    const recorder = new MediaRecorder(stream, {
      mimeType,
      videoBitsPerSecond,
      videoKeyFrameIntervalDuration: keyframeMs,
    });
    const chunks = [];
    recorder.ondataavailable = (e) => {
      if (e.data && e.data.size) chunks.push(e.data);
    };
    // Paint right away: the recorder only starts once a frame arrives (do not wait for
    // its start event first). Headless Chrome runs animation frames far above 60 per
    // second, so frames are painted at most every 1/60 s to leave the encoder room.
    recorder.start(1000);
    const t0 = performance.now();
    renderAt(0);
    await new Promise((resolve) => {
      let painted = t0;
      const frame = (now) => {
        const t = (performance.now() - t0) / 1000;
        if (now - painted >= 16) {
          renderAt(Math.min(t, TL.end));
          painted = now;
        }
        if (t < TL.end + holdSeconds) requestAnimationFrame(frame);
        else resolve();
      };
      requestAnimationFrame(frame);
    });
    const stopped = new Promise((r) => (recorder.onstop = r));
    recorder.stop();
    await stopped;
    stream.getTracks().forEach((track) => track.stop());
    recorded = new Blob(chunks, { type: recorder.mimeType });
    return { size: recorded.size, mimeType: recorder.mimeType, seconds: (performance.now() - t0) / 1000 };
  }

  // Base64 of a slice of the last recording, for the recorder script to collect.
  function readChunk(offset, length) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result).split(",", 2)[1] || "");
      reader.onerror = () => reject(reader.error);
      reader.readAsDataURL(recorded.slice(offset, offset + length));
    });
  }

  // A still of time t as a data URL (the poster is still(0)).
  function still(t, type = "image/png") {
    renderAt(t);
    return canvas.toDataURL(type);
  }

  window.storyboard = { width: W, height: H, end: TL.end, ready, renderAt, record, readChunk, still };

  // Preview: play once on request; never loop (brand §8).
  const button = document.getElementById("play");
  ready.then(() => {
    if (!button) return;
    button.disabled = false;
    button.addEventListener("click", async () => {
      button.disabled = true;
      await playOnce();
      button.disabled = false;
      button.textContent = "Play again";
    });
  });
})();
