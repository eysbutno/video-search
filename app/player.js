// Playback controls: press and hold to fast-forward, and a bar to scrub with.

import { fmtTime, h } from './util.js'

const HOLD_MS = 350 // a shorter press is a normal tap
const FAST = 2
const UNDER_HEIGHT = 28 // px; the bar and the area to grab it by, as in .scrub.under
const MOVED = 10 // px; further than this before the hold starts and it's a scroll or a drag

/**
 * Play at double speed while the video in `el` is pressed. The click that ends a hold is
 * swallowed, so it doesn't also pause. Presses in the bottom `ignoreBottom` px are left alone.
 */
export function holdToFastForward(el, ignoreBottom = 0) {
  let swallow = false

  el.addEventListener('pointerdown', (e) => {
    swallow = false
    const video = e.target
    if (!(video instanceof HTMLVideoElement) || !e.isPrimary || e.button !== 0) return
    if (e.clientY > video.getBoundingClientRect().bottom - ignoreBottom) return

    const listening = new AbortController()
    const badge = h('div', { class: 'speed-badge' }, `${FAST}× speed`)
    let holding = false
    const timer = setTimeout(() => {
      holding = true
      swallow = true
      try {
        el.setPointerCapture(e.pointerId) // so letting go elsewhere doesn't click something else
      } catch {}
      video.playbackRate = FAST
      video.play().catch(() => {})
      el.append(badge)
    }, HOLD_MS)
    const stop = () => {
      clearTimeout(timer)
      listening.abort()
      badge.remove()
      if (holding) video.playbackRate = 1
    }

    const opts = { signal: listening.signal }
    window.addEventListener('pointerup', stop, opts)
    window.addEventListener('pointercancel', stop, opts) // the browser took over, to scroll
    window.addEventListener('blur', stop, opts)
    window.addEventListener(
      'pointermove',
      (m) => {
        if (!holding && Math.hypot(m.clientX - e.clientX, m.clientY - e.clientY) > MOVED) stop()
      },
      opts,
    )
    // a long press on a touch screen would open the video's menu
    el.addEventListener('contextmenu', (c) => e.pointerType !== 'mouse' && c.preventDefault(), opts)
  })

  el.addEventListener(
    'click',
    (e) => {
      if (!swallow) return
      swallow = false
      e.preventDefault()
      e.stopImmediatePropagation()
    },
    true,
  )
}

/**
 * A progress bar to drag or tap, covering just the clip if the item is one.
 * Returns {el, attach(video), seekBy(seconds), place(box, floor)}; it stays hidden until a
 * video has loaded enough to know its length and shape.
 */
export function scrubber(item) {
  const buffered = h('span', { class: 'scrub-buffered' })
  const played = h('span', { class: 'scrub-played' })
  const time = h('span', { class: 'scrub-time' })
  const el = h(
    'div',
    { class: 'scrub', role: 'slider', tabindex: 0, 'aria-label': 'Seek', 'aria-valuemin': 0, hidden: true },
    h('div', { class: 'scrub-line' }, buffered, played),
    time,
  )

  let video = null
  let pending = null // where to seek once the current seek is done
  let resume = false

  const from = item.kind === 'clip' ? item.start : 0
  const length = () => {
    if (!video || video.readyState < 1) return 0
    const len = (item.kind === 'clip' ? item.end : video.duration) - from
    return Number.isFinite(len) && len > 0 ? len : 0
  }

  const draw = () => {
    const len = length()
    if (!len) return
    const at = Math.min(len, Math.max(0, (pending ?? video.currentTime) - from))
    played.style.width = `${(100 * at) / len}%`
    time.textContent = `${fmtTime(at)} / ${fmtTime(len)}`
    el.setAttribute('aria-valuemax', Math.round(len))
    el.setAttribute('aria-valuenow', Math.round(at))
    el.setAttribute('aria-valuetext', time.textContent)

    // how far it has loaded, from where it's playing
    let end = 0
    for (let i = 0; i < video.buffered.length; i++) {
      if (video.buffered.start(i) <= video.currentTime + 0.1 && video.buffered.end(i) >= video.currentTime) {
        end = video.buffered.end(i) - from
      }
    }
    buffered.style.width = `${Math.min(100, Math.max(0, (100 * end) / len))}%`
  }

  // One seek at a time: each may be a new request to MEGA, and a drag would make dozens.
  const seek = (t, now = false) => {
    const len = length()
    if (!len) return
    // stop just short of the end, which would loop back to the start
    t = from + Math.min(Math.max(0, len - 0.1), Math.max(0, t - from))
    if (video.seeking && !now) pending = t
    else {
      pending = null
      video.currentTime = t
    }
    draw()
  }

  const seekToPointer = (e, now) => {
    const box = el.getBoundingClientRect()
    seek(from + ((e.clientX - box.left) / box.width) * length(), now)
  }
  el.addEventListener('pointerdown', (e) => {
    if (!length() || !e.isPrimary || e.button !== 0) return
    el.setPointerCapture(e.pointerId)
    el.classList.add('dragging')
    resume = !video.paused
    video.pause()
    seekToPointer(e)
  })
  el.addEventListener('pointermove', (e) => {
    if (el.classList.contains('dragging')) seekToPointer(e)
  })
  el.addEventListener('pointerup', (e) => {
    if (el.classList.contains('dragging')) seekToPointer(e, true)
  })
  el.addEventListener('lostpointercapture', () => {
    if (!el.classList.contains('dragging')) return
    el.classList.remove('dragging')
    if (resume && el.isConnected) video.play().catch(() => {})
  })

  return {
    el,
    attach(v) {
      video = v
      pending = null
      el.hidden = true
      v.addEventListener('loadedmetadata', () => (el.hidden = false))
      for (const event of ['timeupdate', 'progress', 'loadedmetadata']) v.addEventListener(event, draw)
      v.addEventListener('seeked', () => {
        if (pending != null) seek(pending)
        else draw()
      })
    },
    seekBy(seconds) {
      if (length()) seek((pending ?? video.currentTime) + seconds)
    },
    /**
     * Put it right under the picture, which is letterboxed inside `box`, and as wide. If that
     * would run into what starts at `floor` (px from the top), it goes along the bottom instead.
     */
    place(box, floor) {
      if (!video?.videoWidth || !box.clientWidth) return
      const scale = Math.min(box.clientWidth / video.videoWidth, box.clientHeight / video.videoHeight)
      const width = video.videoWidth * scale
      const bottom = (box.clientHeight + video.videoHeight * scale) / 2
      const under = bottom + UNDER_HEIGHT <= floor
      el.classList.toggle('under', under)
      el.style.top = under ? `${bottom}px` : ''
      el.style.left = `${box.offsetLeft + (box.clientWidth - width) / 2}px`
      el.style.width = `${width}px`
    },
  }
}
