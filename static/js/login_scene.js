/* Escena espacial Canvas 2D oficial NanoLabs (login-nanolabs) */
(function () {
  "use strict";

  window.initNanoLabsLoginScene = function initNanoLabsLoginScene() {
    const canvas = document.getElementById("nl-login-canvas");
    const hero = document.getElementById("nl-login-hero");
    if (!canvas) return;

    const ctx = canvas.getContext("2d");
    const reduced = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

    let W = 0;
    let H = 0;
    let dpr = Math.min(window.devicePixelRatio || 1, 2);
    const stars = [];
    const particles = [];
    const ripples = [];
    const mouse = { x: -9999, y: -9999, active: false };

    function resize() {
      W = window.innerWidth;
      H = window.innerHeight;
      canvas.width = Math.floor(W * dpr);
      canvas.height = Math.floor(H * dpr);
      canvas.style.width = W + "px";
      canvas.style.height = H + "px";
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      initStars();
    }

    function initStars() {
      stars.length = 0;
      const count = Math.min(180, Math.floor((W * H) / 9000));
      for (let i = 0; i < count; i++) {
        stars.push({
          x: Math.random() * W,
          y: Math.random() * H,
          r: 0.5 + Math.random() * 1.4,
          alpha: 0.25 + Math.random() * 0.65,
          phase: Math.random() * Math.PI * 2,
          speed: 0.008 + Math.random() * 0.02,
        });
      }
    }

    function buildParticlesFromSvg() {
      const img = new Image();
      img.onload = function () {
        const size = 220;
        const off = document.createElement("canvas");
        off.width = size;
        off.height = size;
        const octx = off.getContext("2d");
        octx.drawImage(img, 0, 0, size, size);
        const data = octx.getImageData(0, 0, size, size).data;

        const cx = W < 960 ? W * 0.5 : W * 0.31;
        const cy = W < 960 ? H * 0.28 : H * 0.5;
        const scale = W < 960 ? 0.85 : 1.15;

        particles.length = 0;
        for (let y = 0; y < size; y += 5) {
          for (let x = 0; x < size; x += 5) {
            const a = data[(y * size + x) * 4 + 3];
            if (a > 90) {
              const tx = cx + (x - size / 2) * scale;
              const ty = cy + (y - size / 2) * scale;
              const angle = Math.atan2(ty - cy, tx - cx);
              const dist = 240 + Math.random() * 340;
              particles.push({
                x: Math.random() * W,
                y: Math.random() * H,
                vx: (Math.random() - 0.5) * 1.6,
                vy: (Math.random() - 0.5) * 1.6,
                tx: tx,
                ty: ty,
                rx: cx + Math.cos(angle) * dist,
                ry: cy + Math.sin(angle) * dist,
                r: 1.3 + Math.random() * 1.4,
                color: Math.random() > 0.28 ? "#FF6600" : "#FDBA74",
              });
            }
          }
        }
      };
      img.src = "/static/nanolabs/logo-nanolabs.svg";
    }

    resize();
    buildParticlesFromSvg();
    window.addEventListener("resize", function () {
      resize();
      buildParticlesFromSvg();
    });

    canvas.addEventListener("mousemove", function (e) {
      mouse.x = e.clientX;
      mouse.y = e.clientY;
      mouse.active = true;
    });
    canvas.addEventListener("mouseleave", function () {
      mouse.active = false;
    });
    canvas.addEventListener("click", function (e) {
      ripples.push({ x: e.clientX, y: e.clientY, r: 4, alpha: 0.7 });
    });

    if (reduced) {
      if (hero) hero.classList.add("visible");
      return;
    }

    const start = performance.now();
    let heroShown = false;

    function tick(now) {
      const elapsed = now - start;
      ctx.clearRect(0, 0, W, H);

      // Cielo estrellado
      for (let i = 0; i < stars.length; i++) {
        const s = stars[i];
        s.phase += s.speed;
        const al = s.alpha * (0.65 + 0.35 * Math.sin(s.phase));
        ctx.fillStyle = "rgba(255,244,230," + al.toFixed(3) + ")";
        ctx.beginPath();
        ctx.arc(s.x, s.y, s.r, 0, Math.PI * 2);
        ctx.fill();
      }

      // Ondas expansivas al clic
      for (let i = ripples.length - 1; i >= 0; i--) {
        const rp = ripples[i];
        rp.r += 5.5;
        rp.alpha *= 0.94;
        ctx.strokeStyle = "rgba(255,102,0," + rp.alpha.toFixed(3) + ")";
        ctx.lineWidth = 1.6;
        ctx.beginPath();
        ctx.arc(rp.x, rp.y, rp.r, 0, Math.PI * 2);
        ctx.stroke();
        if (rp.alpha < 0.02) ripples.splice(i, 1);
      }

      // Fases de partículas: Caos (0-900ms) -> Isotipo (900-3100ms) -> Apertura radial (3100ms+)
      const phaseLogo = elapsed >= 900 && elapsed < 3100;
      const phaseReveal = elapsed >= 3100;
      if (phaseReveal && !heroShown && hero) {
        heroShown = true;
        hero.classList.add("visible");
      }

      for (let i = 0; i < particles.length; i++) {
        const p = particles[i];
        if (phaseLogo) {
          p.vx += (p.tx - p.x) * 0.045;
          p.vy += (p.ty - p.y) * 0.045;
          p.vx *= 0.78;
          p.vy *= 0.78;
        } else if (phaseReveal) {
          p.vx += (p.rx - p.x) * 0.012;
          p.vy += (p.ry - p.y) * 0.012;
          p.vx *= 0.9;
          p.vy *= 0.9;
        } else {
          p.vx += (Math.random() - 0.5) * 0.08;
          p.vy += (Math.random() - 0.5) * 0.08;
          p.vx *= 0.98;
          p.vy *= 0.98;
        }

        if (mouse.active) {
          const dx = p.x - mouse.x;
          const dy = p.y - mouse.y;
          const dist = Math.hypot(dx, dy);
          if (dist > 0 && dist < 110) {
            const f = (110 - dist) / 110;
            p.vx += (dx / dist) * f * 1.6;
            p.vy += (dy / dist) * f * 1.6;
          }
        }

        p.x += p.vx;
        p.y += p.vy;

        ctx.globalAlpha = phaseReveal ? 0.55 : 0.92;
        ctx.fillStyle = p.color;
        ctx.beginPath();
        ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
        ctx.fill();
      }
      ctx.globalAlpha = 1;

      requestAnimationFrame(tick);
    }

    requestAnimationFrame(tick);
  };
})();
