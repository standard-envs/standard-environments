/** Sync both visible text and accessible name on *toggle* for *paused*. */
function setTogglePaused(toggle: HTMLButtonElement, paused: boolean): void {
  toggle.textContent = paused ? "Play" : "Pause";
  toggle.setAttribute("aria-label", paused ? "Play campaign animation" : "Pause campaign animation");
}

/** Wire interactive controls for feature slideshows and visibility-gated loop video playback. */
export function mountFeatureFrames(
  doc: Document,
  matchMediaFn: (query: string) => MediaQueryList = matchMedia,
): void {
  for (const root of doc.querySelectorAll<HTMLElement>("[data-slideshow]")) {
    const slides = root.querySelectorAll<HTMLElement>("[data-slide]");
    const buttons = root.querySelectorAll<HTMLButtonElement>("[data-slide-btn]");
    for (const btn of buttons) {
      btn.addEventListener("click", /** Pin the clicked screenshot slide and sync accessible states. */ () => {
        const picked = btn.dataset.slideBtn ?? "0";
        root.dataset.picked = picked;
        for (const other of buttons) {
          other.setAttribute("aria-pressed", other === btn ? "true" : "false");
        }
        for (const slide of slides) {
          slide.setAttribute("aria-hidden", slide.dataset.slide === picked ? "false" : "true");
        }
      });
    }
  }

  const reduceMotion = matchMediaFn("(prefers-reduced-motion: reduce)");
  const ObserverCtor =
    doc.defaultView?.IntersectionObserver ??
    (typeof IntersectionObserver !== "undefined" ? IntersectionObserver : undefined);
  const syncers: Array<() => void> = [];

  for (const player of doc.querySelectorAll<HTMLElement>("[data-video-player]")) {
    const video = player.querySelector<HTMLVideoElement>(".flowVideo");
    const toggle = player.querySelector<HTMLButtonElement>("[data-video-toggle]");
    if (!video || !toggle) continue;
    let inView = !ObserverCtor;
    let attempt = 0;

    /** Start or pause *video* based on viewport visibility, reduced-motion, and manual pause state. */
    const syncPlayer = () => {
      const current = ++attempt;
      if (reduceMotion.matches || player.dataset.paused === "true" || !inView) {
        video.pause();
        return;
      }
      if (!video.currentSrc) video.load();
      setTogglePaused(toggle, false);
      void video.play().catch(
        /** Restore Play state on blocked playback; ignore superseded or AbortError cancellations. */ (err: unknown) => {
          if (current !== attempt || (err as { name?: string } | null)?.name === "AbortError") return;
          player.dataset.paused = "true";
          setTogglePaused(toggle, true);
        },
      );
    };

    toggle.addEventListener("click", /** Toggle manual pause or retry playback on the looping video. */ () => {
      const paused = player.dataset.paused !== "true";
      player.dataset.paused = paused ? "true" : "false";
      setTogglePaused(toggle, paused);
      if (!paused) inView = true;
      syncPlayer();
    });

    if (ObserverCtor) {
      const observer = new ObserverCtor(
        /** Pause offscreen decoding and start playback once near the viewport. */ (entries) => {
          for (const entry of entries) {
            if (entry.target === player) inView = entry.isIntersecting;
          }
          syncPlayer();
        },
        { rootMargin: "200px 0px" },
      );
      observer.observe(player);
    }

    syncers.push(syncPlayer);
    syncPlayer();
  }

  reduceMotion.addEventListener("change", /** Re-evaluate all loop players when reduced-motion changes. */ () => {
    for (const sync of syncers) sync();
  });
}
