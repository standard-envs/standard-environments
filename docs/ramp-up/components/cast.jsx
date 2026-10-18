'use client'

import { useEffect, useRef } from 'react'
import 'asciinema-player/dist/bundle/asciinema-player.css'

/** Plays an asciicast file with asciinema-player; src is an absolute /media path. */
export function Cast({ src, rows = 20, speed = 1 }) {
  const ref = useRef(null)
  useEffect(() => {
    let player
    let cancelled = false
    import('asciinema-player').then(AsciinemaPlayer => {
      if (cancelled || !ref.current) return
      player = AsciinemaPlayer.create(src, ref.current, { rows, speed, fit: 'width', idleTimeLimit: 2 })
    })
    return () => {
      cancelled = true
      if (player && player.dispose) player.dispose()
    }
  }, [src, rows, speed])
  return <div ref={ref} />
}
