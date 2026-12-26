const fs = require('fs');
const path = require('path');
const { spawn } = require('child_process');

const PROJECT_ROOT = path.resolve(__dirname, '..');
const DEFAULT_MAX_TOKENS = 240;
const DEFAULT_OVERLAP_TOKENS = 32;
const DEFAULT_TOP_K = 3;
const DEFAULT_MIN_SCORE = 0.25;

function getPythonExecutable() {
    const winVenv = path.join(PROJECT_ROOT, '.venv', 'Scripts', 'python.exe');
    if (fs.existsSync(winVenv)) return winVenv;
    const posixVenv = path.join(PROJECT_ROOT, '.venv', 'bin', 'python');
    if (fs.existsSync(posixVenv)) return posixVenv;
    return 'python';
}

// --- Persistent Offline Python Worker (loads MiniLM once per session) ---
let workerProc = null;
let workerBuffer = '';
let nextReqId = 1;
const pendingRequests = new Map();

function rejectAllPending(reason) {
    for (const [, { reject }] of pendingRequests) {
        reject(new Error(reason));
    }
    pendingRequests.clear();
}

function ensureWorker() {
    if (workerProc && !workerProc.killed && workerProc.exitCode === null) {
        return workerProc;
    }

    const pythonPath = getPythonExecutable();
    const ragScriptPath = path.join(__dirname, 'rag_handler.py');

    workerBuffer = '';
    workerProc = spawn(pythonPath, [ragScriptPath, 'serve'], {
        cwd: PROJECT_ROOT,
        stdio: ['pipe', 'pipe', 'pipe'],
        env: {
            ...process.env,
            HF_HUB_OFFLINE: '1',
            TRANSFORMERS_OFFLINE: '1',
            PYTHONUNBUFFERED: '1',
            PYTHONIOENCODING: 'utf-8',
            PYTHONUTF8: '1',
        },
    });

    // Decode as streaming UTF-8 so multi-byte characters split across chunks stay intact.
    workerProc.stdout.setEncoding('utf8');
    workerProc.stderr.setEncoding('utf8');

    workerProc.stdout.on('data', (chunk) => {
        workerBuffer += chunk;
        let newlineIdx;
        while ((newlineIdx = workerBuffer.indexOf('\n')) !== -1) {
            const line = workerBuffer.slice(0, newlineIdx).trim();
            workerBuffer = workerBuffer.slice(newlineIdx + 1);
            if (!line) continue;

            try {
                const msg = JSON.parse(line);
                const pending = pendingRequests.get(msg.id);
                if (pending) {
                    pendingRequests.delete(msg.id);
                    pending.resolve(msg);
                }
            } catch (err) {
                console.error('Worker sent non-JSON line:', line);
            }
        }
    });

    workerProc.stderr.on('data', (chunk) => {
        console.log('[PDF Worker]', chunk.trim());
    });

    workerProc.on('error', (err) => {
        console.error('PDF worker failed to start:', err);
        workerProc = null;
        rejectAllPending(`Failed to start Python worker: ${err.message}`);
    });

    workerProc.on('close', (code) => {
        console.log(`PDF worker exited (code=${code})`);
        workerProc = null;
        rejectAllPending('PDF worker stopped unexpectedly.');
    });

    return workerProc;
}

function sendWorkerRequest(payload) {
    return new Promise((resolve, reject) => {
        const proc = ensureWorker();
        const id = nextReqId++;
        pendingRequests.set(id, { resolve, reject });
        try {
            proc.stdin.write(JSON.stringify({ id, ...payload }) + '\n');
        } catch (err) {
            pendingRequests.delete(id);
            reject(err);
        }
    });
}

function stopWorker() {
    if (!workerProc) return;
    const proc = workerProc;
    workerProc = null;
    try {
        proc.stdin.write(JSON.stringify({ id: 0, cmd: 'shutdown' }) + '\n');
    } catch (_) {
        // Ignore pipe errors during teardown
    }
    setTimeout(() => {
        try {
            if (proc.exitCode === null) proc.kill();
        } catch (_) {
            // Already exited
        }
    }, 300);
}

window.addEventListener('beforeunload', stopWorker);

// --- DOM References ---
const pdfDropArea = document.getElementById('pdf-drop-area');
const pdfBrowseBtn = document.getElementById('pdf-browse-btn');
const pdfFileInput = document.getElementById('pdf-file-input');
const pdfFileList = document.getElementById('pdf-file-list');
const pdfStatus = document.getElementById('pdf-status');
const pdfSubmitBtn = document.getElementById('pdf-submit-btn');
const askQuestionBtn = document.getElementById('ask-question-btn');
const pdfChatInput = document.getElementById('pdf-chat-input');
const answerDisplay = document.getElementById('answer-display');
const answerContent = document.getElementById('answer-content');

let pdfFiles = [];
let currentPdfPaths = {};
let pdfDoc = null;

function setStatus(text, color = 'green', autoHideMs = 0) {
    pdfStatus.textContent = text;
    pdfStatus.style.color = color;
    pdfStatus.style.display = 'block';
    if (autoHideMs > 0) {
        setTimeout(() => {
            if (pdfStatus.textContent === text) {
                pdfStatus.style.display = 'none';
            }
        }, autoHideMs);
    }
}

function escapeHtml(text) {
    return String(text ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function sanitizeDisplayText(text) {
    // Strip control chars while preserving meaningful Unicode punctuation.
    return String(text ?? '').replace(/[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]/g, '').trim();
}

pdfDropArea.addEventListener('click', () => pdfFileInput.click());
pdfBrowseBtn.addEventListener('click', (e) => { e.stopPropagation(); pdfFileInput.click(); });
pdfFileInput.addEventListener('change', (e) => {
    for (const file of e.target.files) {
        if (!pdfFiles.some((f) => f.name === file.name)) {
            pdfFiles.push(file);
        }
    }
    renderPdfFileList();
});
pdfDropArea.addEventListener('dragover', (e) => { e.preventDefault(); pdfDropArea.style.background = '#f0f0f0'; });
pdfDropArea.addEventListener('dragleave', (e) => { e.preventDefault(); pdfDropArea.style.background = ''; });
pdfDropArea.addEventListener('drop', (e) => {
    e.preventDefault();
    pdfDropArea.style.background = '';
    for (const file of e.dataTransfer.files) {
        if (file.type === 'application/pdf' && !pdfFiles.some((f) => f.name === file.name)) {
            pdfFiles.push(file);
        }
    }
    renderPdfFileList();
});

function renderPdfFileList() {
    pdfFileList.innerHTML = '';
    pdfFiles.forEach((file, idx) => {
        const fileDiv = document.createElement('div');
        fileDiv.innerHTML =
            `<span style="font-size:1.2rem; margin-right:8px;">📄</span>` +
            `<span style="flex:1;">${escapeHtml(file.name)}</span>` +
            `<span style="color:#888; font-size:0.95rem; margin-right:8px;">${(file.size / 1024 / 1024).toFixed(1)}MB</span>` +
            `<button class="remove-btn" onclick="removePdfFile(${idx})">✕</button>`;
        pdfFileList.appendChild(fileDiv);
    });
}

window.removePdfFile = function (idx) {
    pdfFiles.splice(idx, 1);
    renderPdfFileList();
};

pdfSubmitBtn.addEventListener('click', async () => {
    if (pdfFiles.length === 0) {
        alert('Please select a PDF file to upload.');
        return;
    }

    const file = pdfFiles[0];
    const uploadFolder = path.join(PROJECT_ROOT, 'uploaded_pdfs');

    try {
        if (!fs.existsSync(uploadFolder)) {
            fs.mkdirSync(uploadFolder, { recursive: true });
        }
    } catch (err) {
        console.error('Failed to create upload folder:', err);
        alert('Could not create upload folder. Please check permissions.');
        return;
    }

    const savePath = path.join(uploadFolder, file.name);
    const outputJsonlPath = savePath.replace(/\.pdf$/i, '_chunks.jsonl');
    const embeddingsPath = savePath.replace(/\.pdf$/i, '_embeddings.npy');

    pdfSubmitBtn.disabled = true;
    try {
        const arrayBuffer = await file.arrayBuffer();
        fs.writeFileSync(savePath, Buffer.from(arrayBuffer));

        setStatus('Indexing PDF locally (first run loads MiniLM model)...', '#4a90e2');

        const resp = await sendWorkerRequest({
            cmd: 'index',
            pdf_path: savePath,
            chunks_path: outputJsonlPath,
            embeddings_path: embeddingsPath,
            max_tokens: DEFAULT_MAX_TOKENS,
            overlap_tokens: DEFAULT_OVERLAP_TOKENS,
            force: false,
        });

        if (!resp.ok) {
            console.error('Indexing failed:', resp);
            setStatus(resp.error || 'PDF processing failed.', 'red', 6000);
            return;
        }

        currentPdfPaths = { chunks: outputJsonlPath, embeddings: embeddingsPath, pdf: savePath };
        console.log('PDF index result:', resp);

        if (resp.reused) {
            setStatus('Loaded existing index. Ready for questions!', 'green', 3000);
        } else {
            setStatus(`Done! Indexed ${resp.chunk_count} passages.`, 'green', 3500);
        }

        await renderPDF(savePath);
    } catch (err) {
        console.error('Failed to save or process PDF:', err);
        setStatus(`File processing failed: ${err.message}`, 'red', 6000);
    } finally {
        pdfSubmitBtn.disabled = false;
    }
});

// --- Fast Extractive Question Answering (reuses loaded model & cached index) ---
askQuestionBtn.addEventListener('click', async () => {
    const question = pdfChatInput.value.trim();
    if (!question) {
        alert('Please enter a question.');
        return;
    }

    if (!currentPdfPaths.chunks || !fs.existsSync(currentPdfPaths.chunks)) {
        alert('Please upload and process a PDF first.');
        return;
    }

    askQuestionBtn.textContent = 'Searching...';
    askQuestionBtn.disabled = true;
    answerDisplay.style.display = 'none';

    try {
        const resp = await sendWorkerRequest({
            cmd: 'answer',
            chunks_path: currentPdfPaths.chunks,
            embeddings_path: currentPdfPaths.embeddings,
            question,
            top_k: DEFAULT_TOP_K,
            min_score: DEFAULT_MIN_SCORE,
        });

        answerDisplay.style.display = 'block';

        if (!resp.ok) {
            answerContent.innerHTML =
                `<div class="chatgpt-answer"><div class="answer-bubble" style="border:1px solid #ff5c5c;">${escapeHtml(resp.error || 'Search failed.')}</div></div>`;
            return;
        }

        if (Array.isArray(resp.results) && resp.results.length > 0) {
            renderAnswers(resp.results);
        } else {
            const msg = resp.message || 'The requested information could not be found in this document.';
            answerContent.innerHTML = `<div class="chatgpt-answer"><div class="answer-bubble">${escapeHtml(msg)}</div></div>`;
        }
    } catch (err) {
        answerDisplay.style.display = 'block';
        answerContent.innerHTML =
            `<div class="chatgpt-answer"><div class="answer-bubble" style="border:1px solid #ff5c5c;">${escapeHtml(err.message)}</div></div>`;
        console.error('Answering error:', err);
    } finally {
        askQuestionBtn.textContent = 'Ask Question';
        askQuestionBtn.disabled = false;
    }
});

pdfChatInput.addEventListener('keypress', (e) => {
    if (e.key === 'Enter') {
        askQuestionBtn.click();
    }
});

// Theme toggle logic
const themeToggle = document.getElementById('themeToggle');
let isLight = false;
themeToggle.addEventListener('click', () => {
    isLight = !isLight;
    document.body.classList.toggle('light-mode', isLight);
    themeToggle.textContent = isLight ? '☀️' : '🌙';
});

// Sidebar toggle for three-column layout
const menuToggleBtn = document.getElementById('menuToggleBtn');
const pdfSidebar = document.getElementById('pdfSidebar');
if (menuToggleBtn && pdfSidebar) {
    menuToggleBtn.addEventListener('click', () => {
        pdfSidebar.classList.toggle('sidebar-hidden');
        if (pdfSidebar.classList.contains('sidebar-hidden')) {
            document.getElementById('pdfPanel').style.marginLeft = '32px';
        } else {
            document.getElementById('pdfPanel').style.marginLeft = '';
        }
    });
}

async function renderPDF(fileUrl) {
    const pdfjsLib = window['pdfjs-dist/build/pdf'];
    pdfjsLib.GlobalWorkerOptions.workerSrc = '../lib/pdfjs/pdf.worker.js';

    const scale = 2.5;
    const loadingTask = pdfjsLib.getDocument(fileUrl);
    pdfDoc = await loadingTask.promise;

    const viewer = document.getElementById('pdf-viewer');
    viewer.innerHTML = '';

    for (let pageNum = 1; pageNum <= pdfDoc.numPages; pageNum++) {
        const page = await pdfDoc.getPage(pageNum);
        const viewport = page.getViewport({ scale });

        const canvas = document.createElement('canvas');
        canvas.classList.add('pdf-page-canvas');
        canvas.dataset.page = pageNum;
        canvas.width = viewport.width;
        canvas.height = viewport.height;

        canvas.style.width = (viewport.width / scale) + 'px';
        canvas.style.height = (viewport.height / scale) + 'px';

        const ctx = canvas.getContext('2d');
        await page.render({ canvasContext: ctx, viewport }).promise;

        viewer.appendChild(canvas);
    }
}

function scrollToPage(pageNum) {
    const canvas = document.querySelector(`canvas[data-page="${pageNum}"]`);
    if (canvas) {
        canvas.scrollIntoView({ behavior: 'smooth', block: 'start' });
        canvas.style.boxShadow = '0 0 10px 2px #4a90e2';
        setTimeout(() => (canvas.style.boxShadow = ''), 2000);
    }
}

function renderAnswers(data) {
    const html = ['<div class="chatgpt-answer">'];
    data.forEach((chunk) => {
        const point = escapeHtml(sanitizeDisplayText(chunk.content));
        if (!point) return;
        const title = escapeHtml(chunk.section_title || 'Untitled Section');
        const pageNum = Number(chunk.page) || 1;
        const scoreText =
            typeof chunk.score === 'number' && Number.isFinite(chunk.score)
                ? `Similarity: ${chunk.score.toFixed(2)}`
                : '';

        html.push(
            `<div class="answer-bubble" title="Click to jump to Page ${pageNum}" onclick="scrollToPage(${pageNum})">` +
                `<div class="answer-meta">` +
                    `<span class="answer-page">Page ${pageNum}</span>` +
                    (scoreText ? `<span class="answer-score">${scoreText}</span>` : '') +
                `</div>` +
                `<b style="display:block; text-align:left; margin-bottom:6px;">${title}</b>` +
                `<div>${point}</div>` +
            `</div>`
        );
    });
    html.push('</div>');
    answerContent.innerHTML = html.join('');
}

// --- Resizable Panels Logic for Three-Column Layout ---
function setupResizablePanels() {
    const sidebar = document.getElementById('pdfSidebar');
    const sidebarResizer = document.getElementById('sidebarResizer');
    const pdfPanel = document.getElementById('pdfPanel');
    const pdfResizer = document.getElementById('pdfResizer');

    let isResizingSidebar = false;
    sidebarResizer.addEventListener('mousedown', () => {
        isResizingSidebar = true;
        document.body.style.cursor = 'col-resize';
    });
    document.addEventListener('mousemove', (e) => {
        if (!isResizingSidebar) return;
        let newWidth = e.clientX - sidebar.parentElement.getBoundingClientRect().left;
        newWidth = Math.max(120, Math.min(400, newWidth));
        sidebar.style.width = newWidth + 'px';
    });
    document.addEventListener('mouseup', () => {
        isResizingSidebar = false;
        document.body.style.cursor = '';
    });

    let isResizingPdf = false;
    pdfResizer.addEventListener('mousedown', () => {
        isResizingPdf = true;
        document.body.style.cursor = 'col-resize';
    });
    document.addEventListener('mousemove', (e) => {
        if (!isResizingPdf) return;
        let newWidth = e.clientX - pdfPanel.getBoundingClientRect().left;
        newWidth = Math.max(180, Math.min(900, newWidth));
        pdfPanel.style.width = newWidth + 'px';
    });
    document.addEventListener('mouseup', () => {
        isResizingPdf = false;
        document.body.style.cursor = '';
    });
}

window.addEventListener('DOMContentLoaded', () => {
    setupResizablePanels();
    // Lazily pre-warm the local MiniLM worker so the first question is fast.
    sendWorkerRequest({ cmd: 'warmup' }).catch((err) => {
        console.warn('Background model warmup skipped:', err.message);
    });
});
