import { type BlockSpec, defaultBlockSpecs, imageRender } from "@blocknote/core";
import { docsImageRetryDelay, docsImageUrl, reserveImageLoad } from "./docs-blocks";

const { file, image, video } = defaultBlockSpecs;
// BlockNote 0.58 dropped this property; saved pages carry it and readers honor it, so an edit must not lose it.
const showPreview = { default: true } as const;
const imageProps = { ...image.config.propSchema, showPreview };
const videoProps = { ...video.config.propSchema, showPreview };

/** Whether a saved block shows only its file name. */
function previewHidden(block: { props: object }) { return "showPreview" in block.props && block.props.showPreview === false; }

const videoSpec: typeof video = {
  ...video,
  config: { ...video.config, propSchema: videoProps },
  implementation: {
    ...video.implementation,
    /** Render the native video, or its file name alone when the preview is off. */
    render(block, editor) {
      const native = previewHidden(block) ? file : video;
      return native.implementation.render!.call(this as never, block as never, editor as never);
    },
  },
};

/** Preserve BlockNote's native image controls while sharing reader admission. */
const imageSpec: typeof image = {
  ...image,
  config: { ...image.config, propSchema: imageProps },
  implementation: {
    ...image.implementation,
    /** Render a native image node with shared load admission. */
    render(block, editor) {
      if (previewHidden(block)) return file.implementation.render!.call(this as never, block as never, editor as never);
      const src = docsImageUrl(block.props.url);
      let release: (() => void) | undefined;
      let timer: ReturnType<typeof setTimeout> | undefined;
      let destroyed = false;
      let attempt = 0;
      let round = 0;
      const proxy = new Proxy(editor, {
        /** Intercept only the native preview URL; retain the original editor behavior. */
        get(target, property) {
          if (property !== "resolveFileUrl") return Reflect.get(target, property, target);
          return /** Wait for a shared slot before BlockNote sets its image source. */ () => {
            const ready = new Promise<string>(/** Resolve only when the shared queue admits this image. */ (resolve) => {
              if (!src) return;
              release = reserveImageLoad(/** Release the native renderer once admitted. */ () => resolve(src));
            });
            return new Proxy(ready, {
              /** Avoid starting the native load after its image node is destroyed. */
              get(promise, key) {
                if (key === "then") return /** Gate BlockNote's resolved URL callback. */ (callback: (url: string) => unknown) => promise.then(/** Skip detached images. */ (url) => destroyed ? undefined : callback(url));
                const value = Reflect.get(promise, key, promise);
                return typeof value === "function" ? value.bind(promise) : value;
              },
            });
          };
        },
      });
      let rendered: ReturnType<ReturnType<typeof imageRender>>;
      try { rendered = imageRender()(block, proxy); }
      catch (error) { release?.(); throw error; }
      const element = rendered.dom.querySelector("img");
      const retry = document.createElement("button");
      retry.type = "button"; retry.hidden = true; retry.textContent = `Retry ${block.props.name || "image"}`;
      retry.className = "text-accent underline"; retry.contentEditable = "false";
      /** Release the currently active or queued slot exactly once. */
      function complete() { release?.(); release = undefined; }
      /** Restart an image only after the shared queue admits it. */
      function start() {
        if (!element || !src || destroyed) return;
        release = reserveImageLoad(/** Assign a new URL after admission. */ () => { element.src = `${src}?docsRetry=${round}-${attempt}`; });
      }
      /** Retry failures with the reader's finite backoff. */
      function failed() {
        if (!release || destroyed) return;
        complete();
        if (attempt >= 3) { retry.hidden = false; return; }
        const delay = docsImageRetryDelay(attempt);
        timer = setTimeout(/** Rejoin the shared queue after backoff. */ () => { timer = undefined; attempt += 1; start(); }, delay);
      }
      /** Allow an explicit retry after automatic attempts are exhausted. */
      function retryNow(event: Event) { event.preventDefault(); event.stopPropagation(); retry.hidden = true; attempt = 0; round += 1; start(); }
      if (element) {
        rendered.dom.appendChild(retry);
        element.addEventListener("load", complete);
        element.addEventListener("error", failed);
        retry.addEventListener("click", retryNow);
      } else complete();
      return { ...rendered, destroy: /** Release pending work when BlockNote removes the image. */ () => {
        destroyed = true; if (timer) clearTimeout(timer); complete();
        element?.removeEventListener("load", complete); element?.removeEventListener("error", failed);
        retry.removeEventListener("click", retryNow); rendered.destroy?.();
      } };
    },
  },
};

// BlockNote's own types cannot name the restored property, so the exported specs state it.
// Review note (2026-12-31): the casts stand; docs-editor-images.test.tsx renders both hidden previews through BlockNote.
export const docsEditorVideoSpec = videoSpec as unknown as BlockSpec<"video", typeof videoProps, "none">;
export const docsEditorImageSpec = imageSpec as unknown as BlockSpec<"image", typeof imageProps, "none">;
