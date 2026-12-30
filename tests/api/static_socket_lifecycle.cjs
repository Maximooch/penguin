// Run the shipped inline setup functions offline with deterministic browser events.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')

const flush = () => new Promise(resolve => setImmediate(resolve))
const ticketEndpoint = '/api/v1/auth/ws-ticket'
const protocol = 'penguin.ws.v1'

function responseForTicket(status, grant, headers = {}) {
    return {
        ok: status === 200, status, headers: { get: name => headers[name] || null },
        async json() { return grant },
    }
}

function page(name, hash = '', handleTicket = null) {
    const html = fs.readFileSync(
        path.resolve(__dirname, '../../penguin/web/static', name + '.html'), 'utf8')
    const source = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].at(-1)[1]
    const timers = new Map()
    const sockets = []
    const requests = []
    const location = {
        protocol: 'http:', host: '127.0.0.1:9000', origin: 'http://127.0.0.1:9000',
        pathname: '/', search: '', hash,
    }
    let issued = 0
    let next = 0
    let state
    let mount
    let unmount
    class Socket {
        static CONNECTING = 0
        static OPEN = 1
        static CLOSING = 2
        static CLOSED = 3
        readyState = 0
        sent = []
        constructor(url, offers = []) {
            this.url = url
            this.offers = [...offers]
            sockets.push(this)
        }
        addEventListener(kind, fn) {
            assert.equal(kind, 'open')
            this.verify = fn
        }
        open(selected = this.offers[0] || '') {
            this.protocol = selected
            this.readyState = 1
            let stopped = false
            this.verify?.({ stopImmediatePropagation() { stopped = true } })
            if (!stopped) this.onopen?.()
        }
        close(code = 1000) {
            this.readyState = 3
            this.onclose?.({ code, reason: '' })
        }
        send(data) {
            assert.equal(this.readyState, Socket.OPEN)
            this.sent.push(JSON.parse(data))
        }
        emit(event, data) { this.onmessage({ data: JSON.stringify({ event, data }) }) }
    }
    const context = {
        console: { log() {}, error() {} },
        window: { location },
        history: { replaceState() { location.hash = '' } },
        URLSearchParams, URL, AbortController,
        WebSocket: Socket,
        clearTimeout: id => timers.delete(id),
        setTimeout(fn, delay) { timers.set(++next, { fn, delay }); return next },
        Vue: {
            ref: value => ({ value }),
            computed: getter => ({ get value() { return getter() } }),
            watch() {},
            nextTick: fn => Promise.resolve().then(fn),
            onMounted(fn) { mount = fn },
            onUnmounted(fn) { unmount = fn },
            createApp({ setup }) { return { mount() { state = setup() } } },
        },
        async fetch(url, init = {}) {
            requests.push({ url, hash: location.hash, init })
            if (url === ticketEndpoint) {
                const grant = { protocol, ticket: String(++issued).padStart(43, '0') }
                if (handleTicket) return handleTicket(init, grant)
                return responseForTicket(200, grant)
            }
            const response = {
                conversations: [], models: [], agents: [], conversation_id: 'selected',
                detail: 'Authorization required',
            }
            return {
                status: hash ? 401 : 200, ok: !hash,
                clone() { return this }, async json() { return response },
            }
        },
    }
    assert.ok(html.includes('<script src="/static/websocket-ticket.js"></script>'))
    const helper = fs.readFileSync(
        path.resolve(__dirname, '../../penguin/web/static/websocket-ticket.js'), 'utf8')
    vm.createContext(context)
    vm.runInContext(helper, context, { filename: 'websocket-ticket.js' })
    vm.runInContext(source, context, { filename: name + '.html' })
    return {
        state, mount, unmount, sockets, requests, timers, context,
        tick(ms) {
            for (const [id, timer] of [...timers]) {
                if (timer.delay <= ms && timers.delete(id)) timer.fn()
            }
        },
    }
}

async function checkDashboard() {
    const p = page('dashboard')
    await p.mount()
    assert.equal(p.sockets.length, 2)
    p.tick(60000)
    assert.equal(p.state.tokenUsage.value.total, 0)
    assert.equal(p.state.tokenUsage.value.max, 0)
    assert.equal(p.state.overallPercentage.value, 0)
    assert.equal(p.state.totalMessages.value, 0)
    assert.equal(p.state.totalToolCalls.value, 0)
    assert.equal(p.state.agents.value.length, 0)
    assert.equal(p.state.toolExecutions.value.length, 0)
    const [telemetry, events] = p.sockets
    telemetry.open()
    assert.equal(p.state.connected.value, true)
    telemetry.close(1006)
    telemetry.close(1006)
    events.close(1006)
    assert.equal(p.timers.size, 2)
    p.tick(3000)
    await flush()
    assert.equal(p.sockets.length, 4)
    assert.equal(new Set(p.sockets.map(socket => socket.offers[1])).size, 4)
    assert.equal(p.sockets[0].url, 'ws://127.0.0.1:9000/api/v1/ws/telemetry?interval=2')
    const admissions = p.requests.filter(row => row.url === ticketEndpoint)
    assert.equal(admissions.length, 4)
    assert.equal(JSON.parse(admissions[0].init.body).path, '/api/v1/ws/telemetry')
    assert.equal(JSON.parse(admissions[1].init.body).path, '/api/v1/events/ws')
    telemetry.open()
    assert.equal(p.state.connected.value, false)
    p.sockets[2].open()
    telemetry.close(1008)
    assert.equal(p.state.connected.value, true)
    assert.equal(p.state.authRequired.value, false)
    p.sockets[2].close(1006)
    p.sockets[3].close(1006)
    const queued = [...p.timers.values()]
    p.unmount()
    assert.equal(p.timers.size, 0)
    queued.forEach(timer => timer.fn())
    assert.equal(p.sockets.length, 4)

    const denied = page('dashboard')
    await denied.mount()
    denied.sockets[0].close(1006)
    denied.sockets[1].close(1008)
    assert.equal(denied.state.authRequired.value, true)
    assert.equal(denied.timers.size, 0)
    denied.unmount()
    const early = page('dashboard')
    const pending = early.mount()
    early.unmount()
    await pending
    assert.equal(early.sockets.length, 0)
}

async function checkAbort(action) {
    const p = page('index')
    await p.mount()
    p.state.newMessage.value = 'draft'
    let settled = false
    const send = p.state.sendMessage().then(() => { settled = true })
    const socket = p.sockets[0]
    assert.equal(p.sockets.length, 1)
    assert.equal(p.state.isTyping.value, true)
    assert.equal(p.timers.size, 1)
    if (action === 'timeout') p.tick(10000)
    if (action === 'denied') socket.close(1008)
    if (action === 'protocol') socket.open('')
    if (action === 'error') socket.onerror()
    if (action === 'dropped') socket.close(1006)
    if (action === 'unmount') p.unmount()
    if (action === 'before-send') { socket.open(); socket.close(1008) }
    await new Promise(resolve => setImmediate(resolve))
    assert.equal(settled, true, action + ' must settle the send')
    await send
    assert.equal(p.state.newMessage.value, 'draft')
    assert.equal(p.state.isTyping.value, false)
    assert.equal(p.state.streamProgress.value, null)
    assert.equal(p.state.messages.value.length, 1)
    assert.equal(socket.sent.length, 0)
    if (action === 'denied' || action === 'before-send' || action === 'protocol') {
        assert.equal(p.state.authRequired.value, true)
    }
    p.unmount()
    assert.equal(p.timers.size, 0)
}

async function checkSend() {
    const p = page('index')
    await p.mount()
    const socket = p.sockets[0]
    const request = p.requests.find(row => row.url === ticketEndpoint)
    assert.equal(request.init.credentials, 'same-origin')
    assert.equal(request.init.redirect, 'error')
    assert.equal(request.init.cache, 'no-store')
    assert.equal(request.init.method, 'POST')
    assert.deepEqual(JSON.parse(request.init.body), { path: '/api/v1/chat/stream' })
    assert.equal(socket.offers[0], protocol)
    assert.match(socket.offers[1], /^penguin\.ticket\.[A-Za-z0-9_-]{43}$/)
    assert.equal(socket.url, 'ws://127.0.0.1:9000/api/v1/chat/stream')
    p.state.newMessage.value = 'one'
    const send = p.state.sendMessage()
    await p.state.sendMessage()
    socket.open()
    await send
    assert.equal(p.state.newMessage.value, '')
    assert.equal(socket.sent.length, 1)
    assert.equal(socket.sent[0].conversation_id, 'selected')
    assert.equal(p.timers.size, 0)
    socket.emit('start', {})
    socket.emit('token', { token: 'first' })
    socket.emit('complete', { response: 'first' })
    p.state.newMessage.value = 'two'
    await p.state.sendMessage()
    socket.emit('token', { token: 'second' })
    socket.close(1006)
    assert.equal(p.state.messages.value[2].content, 'first')
    assert.equal(p.state.messages.value[4].content, 'second')
    assert.equal(p.state.isTyping.value, false)
    assert.equal(p.state.streamProgress.value, null)
    assert.equal(socket.sent.length, 2)
    p.tick(30000)
    assert.equal(p.sockets.length, 1)
    p.unmount()
    assert.equal(p.timers.size, 0)
}

async function checkAdmission(name) {
    for (const status of [401, 403]) {
        const p = page(name, '', () => responseForTicket(status))
        await p.mount()
        assert.equal(p.state.authRequired.value, true)
        assert.equal(p.sockets.length, 0)
        assert.equal(p.timers.size, 0)
        p.unmount()
    }
    const disabled = page(name, '', () =>
        responseForTicket(401, null, { 'X-Penguin-Auth': 'disabled' }))
    await disabled.mount()
    assert.equal(disabled.state.authRequired.value, false)
    assert.equal(disabled.sockets.length, name === 'dashboard' ? 2 : 1)
    assert.ok(disabled.sockets.every(socket => !socket.offers.length))
    disabled.unmount()

    for (const answer of [
        responseForTicket(503),
        responseForTicket(200, { protocol, ticket: 'bad' }),
        responseForTicket(200, { protocol: 'foreign', ticket: 'X'.repeat(43) }),
    ]) {
        const p = page(name, '', () => answer)
        await p.mount()
        assert.equal(p.state.authRequired.value, false)
        assert.equal(p.sockets.length, 0)
        p.unmount()
        assert.equal(p.timers.size, 0)
    }
    const pending = []
    const delayed = page(name, '', (init, grant) => new Promise(resolve => {
        pending.push({ signal: init.signal, release: () => resolve(responseForTicket(200, grant)) })
    }))
    const mounted = delayed.mount()
    await flush()
    assert.equal(pending.length, name === 'dashboard' ? 2 : 1)
    let sending
    if (name === 'index') {
        delayed.state.newMessage.value = 'still here'
        sending = delayed.state.sendMessage()
        assert.equal(pending.length, 1)
    }
    delayed.unmount()
    for (const item of pending) {
        assert.equal(item.signal.aborted, true)
        item.release()
    }
    await mounted
    await sending
    if (name === 'index') assert.equal(delayed.state.newMessage.value, 'still here')
    assert.equal(delayed.sockets.length, 0)
    assert.equal(delayed.timers.size, 0)
}

async function checkRetryAfter() {
    const p = page('dashboard', '', (_, grant) =>
        Number(grant.ticket) <= 2
            ? responseForTicket(429, null, { 'Retry-After': '7' })
            : responseForTicket(200, grant))
    await p.mount()
    assert.equal(p.timers.size, 2)
    p.tick(3000)
    await flush()
    assert.equal(p.sockets.length, 0)
    p.tick(7000)
    await flush()
    assert.equal(p.sockets.length, 2)
    p.unmount()
    assert.equal(p.timers.size, 0)
}

async function checkTicketDeadline() {
    const p = page('index', '', init => new Promise((resolve, reject) => {
        init.signal.addEventListener('abort', () => reject(new Error('timeout')), { once: true })
    }))
    const mount = p.mount()
    await flush()
    p.state.newMessage.value = 'unsent'
    const send = p.state.sendMessage()
    p.tick(10000)
    await Promise.all([mount, send])
    assert.equal(p.state.newMessage.value, 'unsent')
    assert.equal(p.state.isTyping.value, false)
    assert.equal(p.sockets.length, 0)
    p.unmount()
    assert.equal(p.timers.size, 0)
}

async function run() {
    for (const name of ['dashboard', 'index']) {
        await checkAdmission(name)
        const p = page(name, '#local_token=fake')
        await p.mount()
        assert.equal(p.requests.length, 1)
        assert.equal(p.requests[0].url, '/api/v1/auth/session')
        assert.equal(p.requests[0].hash, '')
        assert.equal(p.sockets.length, 0)
        p.unmount()
    }
    await checkDashboard()
    await checkRetryAfter()
    await checkTicketDeadline()
    for (const action of ['timeout', 'denied', 'error', 'dropped', 'unmount', 'before-send', 'protocol']) {
        await checkAbort(action)
    }
    await checkSend()
}

// Keep the process alive if a mocked timer leaves a promise unsettled.
const watchdog = setTimeout(() => { throw new Error('Browser lifecycle did not settle') }, 5000)
run().catch(error => { console.error(error); process.exitCode = 1 })
    .finally(() => clearTimeout(watchdog))
