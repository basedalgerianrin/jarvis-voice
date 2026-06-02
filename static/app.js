// === Elements ===
const pinScreen = document.getElementById('pinScreen');
const session = document.getElementById('session');
const orb = document.getElementById('orb');
const stateLabel = document.getElementById('stateLabel');
const transcriptEl = document.getElementById('transcript');
const pinDots = document.querySelectorAll('.dot');
const pinError = document.getElementById('pinError');
const pauseBtn = document.getElementById('pauseBtn');

let ws = null;
let myVad = null;
let speaker = null;
let authToken = null;
let currentState = 'idle';
let micActive = false;
let pinCode = '';

// === PIN Entry ===
document.querySelectorAll('.pin-key').forEach(btn => {
    btn.addEventListener('click', () => {
        const key = btn.dataset.key;
        if (!key) return;
        if (key === 'del') {
            pinCode = pinCode.slice(0, -1);
        } else if (pinCode.length < 4) {
            pinCode += key;
        }
        updatePinDots();
        if (pinCode.length === 4) submitPin();
    });
});

function updatePinDots() {
    pinDots.forEach((dot, i) => {
        dot.classList.toggle('filled', i < pinCode.length);
        dot.classList.remove('error');
    });
    pinError.textContent = '';
}

async function submitPin() {
    try {
        // Check PIN first (fast, no permissions needed)
        const resp = await fetch('/auth', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ pin: pinCode }),
        });
        const data = await resp.json();

        if (data.token) {
            authToken = data.token;
            // Show a "Tap to start" overlay for mic/audio unlock
            showStartOverlay();
        } else {
            pinDots.forEach(d => d.classList.add('error'));
            pinError.textContent = 'Wrong PIN';
            setTimeout(() => { pinCode = ''; updatePinDots(); }, 600);
        }
    } catch (e) {
        pinError.textContent = 'Connection error';
        pinCode = '';
        updatePinDots();
    }
}

function showStartOverlay() {
    // Replace PIN pad with a big "Tap to start" button
    // This gives us a fresh user gesture for mic + audio
    const container = document.querySelector('.pin-container');
    container.innerHTML = `
        <div class="pin-orb"><div class="start-ring"></div></div>
        <p class="pin-title">JARVIS</p>
        <button class="start-btn" id="startBtn">Tap to start</button>
    `;
    document.getElementById('startBtn').addEventListener('click', () => {
        const btn = document.getElementById('startBtn');
        btn.textContent = 'Starting...';
        btn.disabled = true;

        // Create speaker immediately in gesture context (sync — never await)
        speaker = new Audio();
        speaker.src = 'data:audio/wav;base64,UklGRiQAAABXQVZFZm10IBAAAAABAAEARKwAAIhYAQACABAAZGF0YQAAAAA=';
        speaker.play().catch(() => {});

        // Mic unlock — with 5s timeout so it never hangs
        const micTimeout = new Promise((_, reject) =>
            setTimeout(() => reject(new Error('timeout')), 5000)
        );

        Promise.race([
            navigator.mediaDevices.getUserMedia({ audio: true }),
            micTimeout
        ]).then(stream => {
            stream.getTracks().forEach(t => t.stop());
            startSession();
        }).catch(e => {
            if (e.message === 'timeout') {
                // Mic prompt hung — proceed anyway, VAD will retry
                startSession();
            } else {
                btn.textContent = 'Mic denied — tap again';
                btn.disabled = false;
            }
        });
    });
}

function startSession() {
    pinScreen.style.display = 'none';
    session.style.display = 'flex';
    connect();
    waitForVADThenInit(); // non-blocking — polls for async scripts
    setState('idle');
    micActive = true;
    pauseBtn.textContent = 'Pause';
    pauseBtn.classList.remove('paused');
}

function waitForVADThenInit(attempt = 0) {
    // VAD scripts load async — poll until ready, then init
    if (window.vad && window.vad.MicVAD) {
        initVAD();
        return;
    }
    if (attempt > 20) {
        // 10 seconds passed, scripts never loaded — use fallback
        console.warn('VAD scripts never loaded, using tap-to-talk');
        setupFallback();
        return;
    }
    setTimeout(() => waitForVADThenInit(attempt + 1), 500);
}

// === WebSocket ===
let reconnectAttempts = 0;
const MAX_RECONNECT_DELAY = 30000;
const BASE_RECONNECT_DELAY = 1000;

function connect() {
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    ws = new WebSocket(`${proto}//${location.host}/ws`);
    ws.binaryType = 'blob';
    ws.onopen = () => {
        ws.send('auth:' + authToken);
        reconnectAttempts = 0;
    };
    ws.onclose = () => {
        reconnectAttempts++;
        const delay = Math.min(MAX_RECONNECT_DELAY, BASE_RECONNECT_DELAY * Math.pow(2, reconnectAttempts - 1) + Math.random() * 1000);
        console.warn(`WS closed. Reconnect in ${(delay / 1000).toFixed(1)}s`);
        setTimeout(connect, delay);
    };
    ws.onmessage = (event) => {
        if (event.data instanceof Blob) {
            playAudio(event.data);
        } else {
            handleMessage(JSON.parse(event.data));
        }
    };
}

function handleMessage(msg) {
    switch (msg.type) {
        case 'auth':
            if (msg.status !== 'ok') {
                session.style.display = 'none';
                pinScreen.style.display = 'flex';
                pinCode = '';
                updatePinDots();
                pinError.textContent = 'Session expired';
            }
            break;
        case 'state':
            setState(msg.state);
            break;
        case 'transcript':
            transcriptEl.textContent = msg.text;
            break;
        case 'response':
            transcriptEl.textContent = msg.text;
            break;
        case 'audio_done':
            onAudioDone();
            break;
        case 'interrupted':
            stopAudio(); // flush queue on interrupt
            setState(micActive ? 'idle' : 'paused');
            break;
        case 'error':
            transcriptEl.textContent = msg.message;
            break;
    }
}

// === Orb tap = INTERRUPT only ===
orb.addEventListener('click', () => {
    if (currentState === 'thinking' || currentState === 'speaking') {
        stopAudio();
        sendControl('interrupt');
        setState(micActive ? 'idle' : 'paused');
    }
});

// === Pause button = toggle mic (fully release/reacquire mic hardware) ===
pauseBtn.addEventListener('click', async () => {
    micActive = !micActive;
    if (micActive) {
        // Reacquire mic — re-init VAD with fresh mic stream
        pauseBtn.textContent = 'Starting...';
        try {
            const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
            stream.getTracks().forEach(t => t.stop()); // just unlock, VAD gets its own
        } catch (e) {
            console.error('Mic reacquire failed:', e);
            micActive = false;
            pauseBtn.textContent = 'Resume';
            return;
        }
        if (myVad) {
            myVad.start();
        } else {
            waitForVADThenInit();
        }
        pauseBtn.textContent = 'Pause';
        pauseBtn.classList.remove('paused');
        if (currentState === 'paused') setState('idle');
    } else {
        // Fully destroy VAD — releases mic hardware (saves battery)
        if (myVad) {
            myVad.pause();
            try { myVad.destroy(); } catch (e) {}
            myVad = null;
        }
        pauseBtn.textContent = 'Resume';
        pauseBtn.classList.add('paused');
        if (currentState === 'idle' || currentState === 'listening') setState('paused');
    }
});

function sendControl(cmd) {
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(cmd);
}

// === State Machine ===
function setState(state) {
    currentState = state;
    orb.className = 'orb ' + state;

    // Lock VAD during thinking/speaking — prevent background noise interrupts
    if (myVad && micActive) {
        if (state === 'thinking' || state === 'speaking') {
            myVad.pause();
        } else if (state === 'idle') {
            myVad.start();
        }
    }

    const labels = {
        idle: 'Listening...',
        paused: 'Paused',
        listening: 'Listening...',
        thinking: 'Thinking...',
        speaking: '',
    };
    stateLabel.textContent = labels[state] || '';
    stateLabel.className = 'label' + (['listening', 'thinking'].includes(state) ? ' active' : '');
}

// === Audio Queue (interrupt-driven: play chunks as they arrive) ===
let audioQueue = [];
let isPlaying = false;
let audioDone = false; // server signals all chunks sent

async function playAudio(blob) {
    if (!speaker) return;
    audioQueue.push(blob);
    if (!isPlaying) playNext();
}

async function playNext() {
    if (audioQueue.length === 0) {
        isPlaying = false;
        // Only return to idle when server confirmed all chunks sent
        if (audioDone) {
            audioDone = false;
            setState(micActive ? 'idle' : 'paused');
            transcriptEl.textContent = '';
        }
        return;
    }
    isPlaying = true;
    const blob = audioQueue.shift();
    const url = URL.createObjectURL(blob);
    speaker.src = url;
    speaker.onended = () => {
        URL.revokeObjectURL(url);
        playNext(); // immediately play next chunk — no gap
    };
    speaker.onerror = () => {
        URL.revokeObjectURL(url);
        playNext();
    };
    try { await speaker.play(); } catch (e) {
        console.error("Audio playback error:", e);
        URL.revokeObjectURL(url);
        playNext();
    }
}

function onAudioDone() {
    audioDone = true;
    // If queue already drained, go idle now
    if (!isPlaying && audioQueue.length === 0) {
        audioDone = false;
        setState(micActive ? 'idle' : 'paused');
        transcriptEl.textContent = '';
    }
}

function stopAudio() {
    audioQueue = [];
    audioDone = false;
    isPlaying = false;
    if (speaker && !speaker.paused) {
        speaker.pause();
        speaker.currentTime = 0;
    }
}

// === VAD ===
async function initVAD() {
    if (!window.vad || !window.vad.MicVAD) {
        console.warn('VAD not loaded, using tap-to-talk');
        setupFallback();
        return;
    }
    try {
        myVad = await window.vad.MicVAD.new({
            onSpeechStart: () => {
                if (!micActive) return;
                // Only listen during idle state — locked during thinking/speaking
                if (currentState !== 'idle') return;
                setState('listening');
                transcriptEl.textContent = '';
            },
            onSpeechEnd: (audio) => {
                if (!micActive) return;
                if (currentState !== 'listening') return;
                setState('thinking');
                const wav = float32ToWav(audio, 16000);
                if (ws && ws.readyState === WebSocket.OPEN) ws.send(wav);
            },
            positiveSpeechThreshold: 0.8,
            negativeSpeechThreshold: 0.4,
            minSpeechFrames: 5,
            redemptionFrames: 12,
        });
        myVad.start();
    } catch (err) {
        console.error('VAD failed:', err);
        setupFallback();
    }
}

function float32ToWav(samples, sr) {
    const buf = new ArrayBuffer(44 + samples.length * 2);
    const v = new DataView(buf);
    const w = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
    w(0, 'RIFF'); v.setUint32(4, 36 + samples.length * 2, true);
    w(8, 'WAVE'); w(12, 'fmt ');
    v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
    v.setUint32(24, sr, true); v.setUint32(28, sr * 2, true);
    v.setUint16(32, 2, true); v.setUint16(34, 16, true);
    w(36, 'data'); v.setUint32(40, samples.length * 2, true);
    let o = 44;
    for (let i = 0; i < samples.length; i++) {
        const s = Math.max(-1, Math.min(1, samples[i]));
        v.setInt16(o, s < 0 ? s * 0x8000 : s * 0x7FFF, true);
        o += 2;
    }
    return new Blob([buf], { type: 'audio/wav' });
}

// === Fallback tap-to-talk ===
function setupFallback() {
    let rec = null, chunks = [], recording = false;
    orb.addEventListener('click', async () => {
        // In fallback mode, orb also does tap-to-talk when idle
        if (currentState === 'thinking' || currentState === 'speaking') {
            stopAudio(); sendControl('interrupt');
            setState('idle');
            return;
        }
        if (recording) {
            if (rec && rec.state === 'recording') rec.stop();
            recording = false;
            setState('thinking');
        } else if (currentState === 'idle') {
            try {
                const s = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
                const mimeType = ['audio/webm;codecs=opus', 'audio/mp4', 'audio/webm']
                    .find(t => MediaRecorder.isTypeSupported(t)) || '';
                rec = new MediaRecorder(s, mimeType ? { mimeType } : {});
                chunks = [];
                rec.ondataavailable = e => { if (e.data.size > 0) chunks.push(e.data); };
                rec.onstop = () => {
                    s.getTracks().forEach(t => t.stop());
                    const b = new Blob(chunks, { type: 'audio/webm' });
                    if (b.size > 0 && ws && ws.readyState === WebSocket.OPEN) ws.send(b);
                };
                rec.start();
                recording = true;
                setState('listening');
                transcriptEl.textContent = '';
            } catch (e) { console.error('Mic error:', e); }
        }
    });
}

// === iOS Page Visibility — reconnect on resume ===
document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible' && authToken) {
        // Reconnect WS if dead
        if (!ws || ws.readyState === WebSocket.CLOSED) {
            reconnectAttempts = 0;
            connect();
        }
        // Restart VAD if mic was active
        if (myVad && micActive && currentState === 'idle') {
            try { myVad.start(); } catch (e) { /* already running */ }
        }
    }
});

if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js').catch(() => {});
}
