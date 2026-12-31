import { initBarrack } from './barrack.js'
import { renderPanels } from './panels.js'

const $ = selector => document.querySelector(selector)
const input = $('#chat textarea')
const dialog = $('dialog')
const phone = matchMedia('(max-width: 1000px)')
const chats = new Map()
const drafts = new Set()
let current = blank()
let recent = []
let blocked = false

function blank(id = null) {
  return { id, draft: '', turns: id ? null : [], sending: false, retry: null }
}

function pending(chat) {
  const last = chat.turns?.at(-1)
  return last && Object.values(last.results).some(result => result.status === 'pending')
}

function composer() {
  const { draft, sending, retry, turns, full } = current
  const busy = pending(current)
  const tooLong = [...draft].length > 16000
  const atLimit = full || turns?.length >= 100
  const locked = blocked || sending || busy || !turns || current.refreshing
  if (input.value !== draft) input.value = draft
  input.readOnly = sending
  $('#send').disabled = !!(locked || atLimit || !draft.trim() || tooLong || retry?.prompt === draft)
  $('#retry').hidden = !retry || blocked
  $('#retry').disabled = !!(sending || busy)
  $('#carry').hidden = !atLimit || blocked
  $('#message').textContent = blocked ? '' : sending ? 'Sending…'
    : current.readError || current.error?.message || (atLimit ? 'This chat is full.'
      : tooLong ? 'Shorten the prompt to 16,000 characters.' : '')
}

function lists() {
  const entries = recent.map(({ chat_id, title }) => {
    if (!chats.has(chat_id)) chats.set(chat_id, blank(chat_id))
    const chat = chats.get(chat_id)
    chat.title = title
    return entry(chat, title)
  })
  $('#recents').replaceChildren(...entries)
  $('#drafts').replaceChildren(...Array.from(drafts, chat =>
    entry(chat, (chat.sending ? 'Sending · ' : 'Draft · ') + chat.draft)))
  $('#title').textContent = current.title || 'New chat'
}

function entry(chat, title) {
  const button = document.createElement('button')
  button.title = button.textContent = title
  if (chat === current) button.setAttribute('aria-current', 'true')
  button.onclick = () => select(chat)
  return button
}

function select(chat) {
  if (!current.id && (current.draft || current.retry || current.sending)) drafts.add(current)
  drafts.delete(chat)
  current = chat
  dialog.close()
  lists()
  renderPanels(chat)
  refreshChat()
  if (!phone.matches) input.focus()
}

async function api(path, signal, request) {
  const options = { signal, referrerPolicy: 'same-origin', mode: 'same-origin' }
  if (request) Object.assign(options, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: typeof request === 'string' ? request : JSON.stringify(request),
  })
  // AbortError and TimeoutError have numeric DOMException codes. Keep
  // error.code reserved for definite API rejections.
  const response = await fetch('/api/' + path, options).catch(cause => {
    throw new Error('Request interrupted.', { cause })
  })
  if (response.status === 403) {
    blocked = true
    barrack.block()
    $('#access').hidden = false
    stopReads()
    composer()
    throw new Error('Forbidden')
  }
  const data = await response.json().catch(() => null)
  if (!data && response.ok) throw new Error('Missing response')
  if (!response.ok) {
    const error = new Error(data?.error?.message || 'Request failed.')
    if (response.status >= 400 && response.status < 500) error.code = data?.error?.code || 'request_failed'
    throw error
  }
  return data
}

// Each resource has one active read. Superseding a read also invalidates
// its completion, including a reply already queued when the view changed.
function reader() {
  let active, timer
  function stop() {
    clearTimeout(timer)
    active?.abort()
    active = null
  }
  function start(path, success, failure) {
    stop()
    let delay = 1000
    async function read() {
      if (blocked || document.hidden || $('#chat').hidden) return
      const controller = active = new AbortController()
      const timeout = setTimeout(() => controller.abort(), 12000)
      try {
        const data = await api(path, controller.signal)
        if (active !== controller || blocked) return
        delay = 1000
        if (success(data)) timer = setTimeout(read, delay)
      } catch (error) {
        if (active !== controller || blocked) return
        failure(error.code ? error.message : 'Connection lost. Reconnecting…')
        if (!error.code) {
          delay = Math.min(delay * 2, 30000)
          timer = setTimeout(read, delay)
        }
      } finally {
        clearTimeout(timeout)
      }
    }
    read()
  }
  return { start, stop }
}

const summaries = reader()
const snapshot = reader()
function stopReads() {
  summaries.stop()
  snapshot.stop()
}

function refreshList() {
  summaries.start('chats', data => {
    recent = data.chats
    $('#listStatus').textContent = recent.length ? '' : 'No chats yet'
    lists()
  }, message => { $('#listStatus').textContent = message })
}

function refreshChat() {
  snapshot.stop()
  const chat = current
  if (chat.id) {
    chat.refreshing = true
    snapshot.start('chats/' + chat.id, data => {
      chat.turns = data.turns
      chat.title = data.title
      $('#title').textContent = data.title
      chat.refreshing = false
      chat.readError = ''
      if (chat.error?.code === 'chat_busy' && !pending(chat)) chat.error = null
      if (chat.retry && data.turns.some(turn => turn.turn_id === chat.retry.turn_id)) {
        acknowledge(chat, chat.retry)
      }
      renderPanels(chat)
      composer()
      return pending(chat)
    }, message => {
      chat.readError = message
      renderPanels(chat)
      composer()
    })
  }
  composer()
}

function acknowledge(chat, request) {
  if (chat.draft === request.prompt) chat.draft = ''
  chat.retry = null
  chat.error = null
}

async function send(chat, request) {
  if (blocked || chat.sending || pending(chat)) return
  chat.sending = true
  chat.error = null
  composer()
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), 15000)
  try {
    const receipt = await api('turns', controller.signal, request)
    acknowledge(chat, request)
    if (!chat.id) {
      drafts.delete(chat)
      chat.id = receipt.chat_id
      chats.set(chat.id, chat)
    }
    refreshList()
    if (current === chat) refreshChat()
  } catch (error) {
    if (error.code) {
      chat.error = error
      chat.retry = null
      if (error.code === 'chat_full') chat.full = true
      if (current === chat && ['chat_busy', 'chat_full'].includes(error.code)) refreshChat()
    } else {
      chat.retry = request
      chat.error = { message: 'Delivery uncertain. Retry sends the original prompt.' }
    }
  } finally {
    clearTimeout(timeout)
    chat.sending = false
    lists()
    composer()
  }
}

input.oninput = () => {
  current.draft = input.value
  if (!current.retry) current.error = null
  composer()
}
input.onkeydown = event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault()
    $('#chat form').requestSubmit()
  }
}
$('#chat form').onsubmit = event => {
  event.preventDefault()
  if (!$('#send').disabled) {
    send(current, { turn_id: crypto.randomUUID(), chat_id: current.id, prompt: current.draft })
  }
}
$('#retry').onclick = () => send(current, current.retry)
$('#carry').onclick = () => select({ ...blank(), draft: current.draft })
$('#new').onclick = () => select(blank())
$('#menu').onclick = () => dialog.showModal()
$('#close').onclick = () => dialog.close()
dialog.onclick = event => {
  if (event.clientX > dialog.getBoundingClientRect().right) dialog.close()
}
function layout() {
  dialog.close()
  const parent = phone.matches ? dialog : $('aside')
  parent.append($('#sidebar'))
}
phone.onchange = layout
layout()

function resume() {
  if (document.hidden || $('#chat').hidden || blocked) return stopReads()
  refreshList()
  refreshChat()
}
const barrack = initBarrack(api)
function switchModule(chat) {
  $('#chat').hidden = !chat
  $('#barrack').hidden = chat
  $('#llm').setAttribute('aria-pressed', chat)
  $('#training').setAttribute('aria-pressed', !chat)
  document.title = 'AI-Hub · ' + (chat ? 'LLM Chat' : 'Training Barrack')
  barrack.resume()
  if (!chat) barrack.refresh()
  resume()
}
$('#llm').onclick = () => switchModule(true)
$('#training').onclick = () => switchModule(false)
document.addEventListener('visibilitychange', resume)
window.addEventListener('pageshow', event => { if (event.persisted) resume() })
lists()
renderPanels(current)
resume()
