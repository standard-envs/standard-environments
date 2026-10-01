import { type RefObject, useEffect, useRef } from "react";

/** True while the component is mounted; a late callback reads it before navigating.
 * Set in an effect, so StrictMode's mount, cleanup, mount leaves it true. */
export function useMountedRef(): RefObject<boolean> {
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  return mounted;
}
