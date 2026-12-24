// Editor for a file's or folder's tags (exact, searchable with #tag) and fuzzy caption
// (free text blended into its embeddings once the index is rebuilt).

import { api, fill, h, icon, toast } from './util.js'

/** Split "dog, #beach  sunset" into ['dog', 'beach', 'sunset']. */
const parseTags = (text) =>
  text
    .split(/[\s,]+/)
    .map((t) => t.replace(/^#+/, '').trim().toLowerCase())
    .filter(Boolean)

/**
 * target: {handle, path} for a file or {folder} for a folder.
 * onTags(allTags) is called after tags change, with own and inherited tags together.
 */
export function metaEditor(target, { onTags = () => {}, onFolder = null } = {}) {
  const root = h('div', { class: 'meta' }, h('p', { class: 'muted small' }, 'loading tags…'))
  const what = target.folder ? 'folder' : 'file'
  let meta = null

  async function send(path, body) {
    meta = await api(path, { json: { ...target, ...body } })
    render()
    onTags([...new Set([...meta.tags, ...meta.inherited_tags.map((t) => t.tag)])].sort())
  }

  function folderLink(folder) {
    return onFolder
      ? h('button', { type: 'button', class: 'link-btn', onclick: () => onFolder(folder) }, folder)
      : h('span', {}, folder)
  }

  function render() {
    const tagInput = h('input', {
      type: 'text',
      placeholder: 'add tags…',
      'aria-label': 'Add tags',
      autocomplete: 'off',
      spellcheck: 'false',
      enterkeyhint: 'done',
    })
    const tagForm = h(
      'form',
      {
        class: 'tag-add',
        onsubmit: async (e) => {
          e.preventDefault()
          const add = parseTags(tagInput.value)
          if (!add.length) return
          try {
            await send('/api/tags', { add })
            root.querySelector('.tag-add input')?.focus()
          } catch (err) {
            toast(err.message)
          }
        },
      },
      tagInput,
      h('button', { type: 'submit', class: 'sketch-btn small' }, 'add'),
    )

    const chips = meta.tags.map((t) =>
      h(
        'span',
        { class: 'chip' },
        `#${t}`,
        h(
          'button',
          {
            type: 'button',
            'aria-label': `Remove tag ${t}`,
            onclick: () => send('/api/tags', { remove: [t] }).catch((err) => toast(err.message)),
          },
          icon('x', 'icon xs'),
        ),
      ),
    )
    const inherited = meta.inherited_tags.map((t) =>
      h('span', { class: 'chip inherited', title: `from ${t.folder}` }, `#${t.tag}`),
    )

    const area = h('textarea', {
      rows: 3,
      placeholder: `describe this ${what}… e.g. "spring trip to kyoto with family"`,
      'aria-label': 'Fuzzy caption',
    })
    area.value = meta.caption || ''
    const status = h('span', { class: 'muted small' })
    const save = h(
      'button',
      {
        type: 'button',
        class: 'sketch-btn small',
        onclick: async () => {
          save.disabled = true
          status.textContent = area.value.trim() ? 'embedding…' : 'removing…'
          try {
            await send('/api/caption', { caption: area.value })
            toast('caption saved, search updates in a moment')
          } catch (err) {
            status.textContent = ''
            toast(err.message)
          } finally {
            save.disabled = false
          }
        },
      },
      'save caption',
    )
    const ic = meta.inherited_caption
    const index = meta.index?.state
    if (index === 'pending' || index === 'running') status.textContent = 'reindexing…'
    else if (index === 'failed') status.textContent = `reindex failed: ${meta.index.error}`

    fill(root, 
      h('h3', {}, 'tags'),
      h(
        'div',
        { class: 'chips' },
        chips,
        inherited,
        !chips.length && !inherited.length ? h('span', { class: 'muted small' }, 'no tags yet') : null,
      ),
      inherited.length
        ? h('p', { class: 'muted small' }, 'dashed tags come from a folder above; edit them there.')
        : null,
      tagForm,
      h('h3', {}, 'caption'),
      h(
        'p',
        { class: 'muted small' },
        `free text blended into search for this ${what}${target.folder ? ' and everything in it' : ''}.`,
      ),
      area,
      ic
        ? h('p', { class: 'muted small inherited-caption' }, 'also uses ', folderLink(ic.folder), `: “${ic.caption}”`)
        : null,
      h('div', { class: 'caption-actions' }, save, status),
    )
    if (index === 'pending' || index === 'running') watchIndex(status)
  }

  let watching = false
  async function watchIndex(status) {
    if (watching) return
    watching = true
    try {
      await pollIndex(status)
    } finally {
      watching = false
    }
  }
  async function pollIndex(status) {
    for (;;) {
      await new Promise((r) => setTimeout(r, 1500))
      if (!root.isConnected) return
      status = root.querySelector('.caption-actions .muted') || status
      const st = await api('/api/index').catch(() => null)
      if (!st || st.state === 'idle') {
        status.textContent = st ? 'search updated' : ''
        return
      }
      if (st.state === 'failed') {
        status.textContent = `reindex failed: ${st.error}`
        return
      }
    }
  }

  const q = new URLSearchParams(
    target.folder ? { folder: target.folder } : { handle: target.handle, path: target.path || '' },
  )
  api(`/api/meta?${q}`)
    .then((m) => {
      meta = m
      render()
    })
    .catch((err) => fill(root, h('p', { class: 'muted small' }, `couldn't load tags: ${err.message}`)))
  return root
}
