// Run the shipped inline setup functions offline with deterministic browser events.
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')

function page(name, hash = '') {
    const html = fs.readFileSync(
        path.resolve(__dirname, '../../penguin/web/static', name + '.html'), 'utf8')
    const source = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].at(-1)[1]
    const timers = new Map()
    const sockets = []
    const requests = []
    const location = { protocol: 'http:', host: '127.0.0.1:9000', pathname: '/', search: '', hash }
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
        constructor(url) {
            this.url = url
            sockets.push(this)
        }
        open() { this.readyState = 1; this.onopen?.() }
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
        URLSearchParams,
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
        async fetch(url) {
            requests.push({ url, hash: location.hash })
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
    vm.runInNewContext(source, context, { filename: name + '.html' })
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
    assert.equal(p.sockets.length, 4)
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
    if (action === 'denied' || action === 'before-send') {
        assert.equal(p.state.authRequired.value, true)
    }
    p.unmount()
    assert.equal(p.timers.size, 0)
}

async function checkSend() {
    const p = page('index')
    await p.mount()
    const socket = p.sockets[0]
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

async function run() {
    for (const name of ['dashboard', 'index']) {
        const p = page(name, '#local_token=fake')
        await p.mount()
        assert.equal(p.requests.length, 1)
        assert.equal(p.requests[0].url, '/api/v1/auth/session')
        assert.equal(p.requests[0].hash, '')
        assert.equal(p.sockets.length, 0)
        p.unmount()
    }
    await checkDashboard()
    for (const action of ['timeout', 'denied', 'error', 'dropped', 'unmount', 'before-send']) {
        await checkAbort(action)
    }
    await checkSend()
}

run().catch(error => { console.error(error); process.exitCode = 1 })
