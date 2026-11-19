/** Wire interactive controls for feature slideshows and loop video pause/reduced-motion playback. */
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

  /** Resume *video*, reloading sources first when initial reduced-motion skipped selection. */
  const resumeVideo = (video: HTMLVideoElement) => {
    if (!video.currentSrc) video.load();
    void video.play().catch(/** Ignore autoplay rejections. */ () => {});
  };

  for (const player of doc.querySelectorAll<HTMLElement>("[data-video-player]")) {
    const video = player.querySelector<HTMLVideoElement>(".flowVideo");
    const toggle = player.querySelector<HTMLButtonElement>("[data-video-toggle]");
    if (!video || !toggle) continue;
    toggle.addEventListener("click", /** Toggle manual pause on the looping video. */ () => {
      const paused = player.dataset.paused !== "true";
      player.dataset.paused = paused ? "true" : "false";
      toggle.setAttribute("aria-pressed", paused ? "true" : "false");
      toggle.textContent = paused ? "Play" : "Pause";
      if (paused) video.pause();
      else if (!reduceMotion.matches) resumeVideo(video);
    });
  }

  /** Stop or resume loop videos when the reader's reduced-motion setting changes. */
  const syncVideos = () => {
    for (const video of doc.querySelectorAll<HTMLVideoElement>(".flowVideo")) {
      const player = video.closest<HTMLElement>("[data-video-player]");
      if (reduceMotion.matches || player?.dataset.paused === "true") video.pause();
      else resumeVideo(video);
    }
  };
  syncVideos();
  reduceMotion.addEventListener("change", syncVideos);
}
