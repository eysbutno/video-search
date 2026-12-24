// Load tile thumbnails as they come into view, the ones on screen first.
//
// The browser's own loading="lazy" starts thousands of pixels ahead and then works through
// everything it started, in order. So after a scroll the tiles on screen would wait behind
// all the ones already passed.
//
// MEGA's previews take a good part of a second each, but many can be fetched at once. The
// browser only makes six requests at a time, so the server is told in one go which ones will
// be needed (warmPreviews), and has most of them ready by the time an image asks.

import { isLocal } from './util.js'

const MAX_LOADING = 4 // leaves connections for opening files
const AHEAD = 2500 // px around the screen to have the server fetch previews for
const MAX_WARM = 100 // previews to ask for at once

const items = new WeakMap() // img -> its item
const wanted = new Set() // in or near view, and not started yet
const ahead = new Set() // within AHEAD, and not loaded yet
let loading = 0

const observer = new IntersectionObserver(
  (entries) => {
    for (const e of entries) {
      if (e.isIntersecting) wanted.add(e.target)
      else wanted.delete(e.target) // scrolled past, or its view was closed
    }
    pump()
  },
  { rootMargin: '300px 0px' },
)

let warmTimer
const aheadObserver = new IntersectionObserver(
  (entries) => {
    let more = false
    for (const e of entries) {
      if (e.isIntersecting) {
        ahead.add(e.target)
        more = true
      } else ahead.delete(e.target)
    }
    if (!more) return
    clearTimeout(warmTimer)
    warmTimer = setTimeout(() => warmPreviews(byDistance(ahead).map((img) => items.get(img))), 40)
  },
  { rootMargin: `${AHEAD}px 0px` },
)

/** Show item's thumbnail in img once it is in view and it's its turn. */
export function lazyThumb(img, item) {
  items.set(img, item)
  observer.observe(img)
  if (fromMega(item)) aheadObserver.observe(img)
}

const fromMega = (item) => item.remote && !isLocal(item)

/** Have the server fetch these items' previews from MEGA, in this order, instead of any it was asked for before. */
export function warmPreviews(list) {
  const files = list
    .filter(fromMega)
    .slice(0, MAX_WARM)
    .map(({ handle, path }) => ({ handle, path }))
  if (!files.length) return
  fetch('/api/mega/previews', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ files }),
  }).catch(() => {}) // the images still load without it
}

/** The images, nearest to the middle of the screen first. */
function byDistance(imgs) {
  const distance = (img) => {
    const box = img.getBoundingClientRect()
    return Math.abs((box.top + box.bottom - innerHeight) / 2)
  }
  return [...imgs]
    .map((img) => [distance(img), img])
    .sort((a, b) => a[0] - b[0])
    .map(([, img]) => img)
}

function pump() {
  if (loading >= MAX_LOADING || !wanted.size) return
  for (const img of byDistance(wanted).slice(0, MAX_LOADING - loading)) {
    wanted.delete(img)
    observer.unobserve(img)
    loading++
    const done = () => {
      img.removeEventListener('load', done)
      img.removeEventListener('error', done)
      aheadObserver.unobserve(img)
      ahead.delete(img)
      loading--
      pump()
    }
    img.addEventListener('load', done)
    img.addEventListener('error', done)
    img.src = items.get(img).thumb_url
  }
}
