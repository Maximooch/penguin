// One short-lived authorization per socket. Never cache an offer or put it in a URL.
(() => {
    'use strict'

    const protocol = 'penguin.ws.v1'
    const deadlineMs = 10000

    const connect = async (path, controller) => {
        const { signal } = controller
        const url = new URL(path, window.location.origin)
        if (url.origin !== window.location.origin || url.username || url.password || url.hash) {
            throw new Error('Invalid WebSocket target')
        }
        url.protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
        const timeout = setTimeout(() => controller.abort(), deadlineMs)
        try {
            const reply = await fetch('/api/v1/auth/ws-ticket', {
                method: 'POST',
                mode: 'same-origin',
                redirect: 'error',
                credentials: 'same-origin',
                cache: 'no-store',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ path: url.pathname }),
                signal,
            })
            if (signal.aborted) throw new Error('Connection cancelled')
            if (reply.status === 401 && reply.headers.get('X-Penguin-Auth') === 'disabled') {
                return new WebSocket(url.href)
            }
            if (!reply.ok) {
                const error = new Error('WebSocket authorization unavailable')
                error.authorizationRequired = reply.status === 401 || reply.status === 403
                const delay = Number(reply.headers.get('Retry-After'))
                if (Number.isFinite(delay) && delay > 0) {
                    error.retryAfter = Math.max(3000, Math.min(300000, delay * 1000))
                }
                throw error
            }
            const grant = await reply.json()
            if (signal.aborted || grant?.protocol !== protocol ||
                typeof grant.ticket !== 'string' || !/^[A-Za-z0-9_-]{43}$/.test(grant.ticket)) {
                throw new Error('Invalid WebSocket authorization')
            }
            const socket = new WebSocket(url.href, [protocol, 'penguin.ticket.' + grant.ticket])
            socket.addEventListener('open', event => {
                if (socket.protocol !== protocol) {
                    event.stopImmediatePropagation()
                    socket.close(4008, 'Invalid server protocol')
                }
            }, { once: true })
            return socket
        } finally {
            clearTimeout(timeout)
        }
    }

    window.PenguinWebSocket = Object.freeze({ connect })
})()
