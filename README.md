

<a id="nex_off---ai-powered-chatbot-with-offline-capabilities"></a>

<p align="center">
  <img src="assets/banner.gif" alt="NEX_OFF Banner" width="85%">
  
</p>

<h1 align="center">NEX_OFF 🤖</h1>
<p align="center">
AI-Powered Offline-First Chatbot with Document Intelligence
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.8%2B-blue">
  <img src="https://img.shields.io/badge/electron-desktop-success">
  <img src="https://img.shields.io/badge/offline--first-yes-purple">
  <img src="https://img.shields.io/badge/license-MIT-orange">
</p>

## Table of Contents
- [💡 About the Project](#about-the-project)
- [⚡ Quick Start](#quick-start)
- [✨ Features](#features)
- [🖥️ Frontend](#frontend)
- [⚙️ Backend](#backend)
- [🚀 Getting Started](#getting-started)
- [🎥 Demo & Screenshots](#demo--screenshots)
- [🧠 System Architecture](#system-architecture)
- [📴 Offline vs Online Capabilities](#offline-vs-online-capabilities)
- [📊 Results & Use Cases](#results--use-cases)
- [🔒 Security & Privacy](#security--privacy)
- [🚀 Future Enhancements](#future-enhancements)
- [🤝 Contributing](#contributing)
- [🙏 Acknowledgements](#acknowledgements)
- [📜 License](#license)

## ⚡ Quick Start

```bash
git clone <repository-url>
cd NEX_OFF
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
npm install
npm start
```

Open the desktop app and start chatting offline 🚀

<p align="right">(<a href="#nex_off---ai-powered-chatbot-with-offline-capabilities">⬆ Back to top</a>)</p>

## 💡 About the Project
NEX_OFF is an advanced AI-powered chatbot application that combines the power of local processing with cloud-based AI capabilities. Built with a modern tech stack, it offers seamless document processing, intelligent question answering, and natural language understanding both online and offline.

## 🎥 Demo & Screenshots

### 🔐 Authentication Flow (Login)
<p align="center">
  <img src="assets/screenshots/login-demo.gif" width="80%">
</p>
<p align="center"><i>Secure login experience with smooth UI interactions</i></p>

---

### 🌐 Online Mode – Real-Time AI Chat (Light Mode)
<p align="center">
  <img src="assets/screenshots/online-1.png" width="85%">
</p>
<p align="center"><i>Online AI assistant in Light Mode</i></p>

### 🌐 Online Mode – Real-Time AI Chat (Dark Mode)
<p align="center">
  <img src="assets/screenshots/online-2.png" width="85%">
</p>
<p align="center"><i>Online AI assistant in Dark Mode</i></p>

---

### 📄 Chat with PDF – Upload & Question Answering (Light Mode)
<p align="center">
  <img src="assets/screenshots/pdf-qa-1.png" width="85%">
</p>
<p align="center"><i>PDF upload and contextual question answering in Light Mode</i></p>

### 📄 Chat with PDF – Upload & Question Answering (Dark Mode)
<p align="center">
  <img src="assets/screenshots/pdf-qa-2.png" width="85%">
</p>
<p align="center"><i>PDF-based question answering in Dark Mode</i></p>

---

### 📴 Offline Mode – Fully Local AI Assistant (Light Mode)
<p align="center">
  <img src="assets/screenshots/offline-1.png" width="85%">
</p>
<p align="center"><i>Offline AI assistant running fully on local system (Light Mode)</i></p>

### 📴 Offline Mode – Fully Local AI Assistant (Dark Mode)
<p align="center">
  <img src="assets/screenshots/offline-2.png" width="85%">
</p>
<p align="center"><i>Offline-first AI assistant with Dark Mode enabled</i></p>

---

<p align="right">
  (<a href="#nex_off---ai-powered-chatbot-with-offline-capabilities">⬆ Back to top</a>)
</p>

## ✨ Features
- **Document Intelligence**: Upload and process PDFs with advanced text extraction
- **Hybrid AI**: Combine local RAG (Retrieval-Augmented Generation) with cloud-based LLMs
- **Offline-First**: Full functionality without internet connectivity
- **Speech Recognition**: Planned (Vosk model not yet integrated)
- **Cross-Platform**: Desktop application built with Electron.js
- **Secure**: Local data storage (`localStorage` and local JSON)
- **Responsive UI**: Clean, modern interface built with Bootstrap

## 📴 Offline vs Online Capabilities

| Feature | Offline | Online |
|------|------|------|
| Chat Interface | ✅ | ✅ |
| PDF Upload & Parsing | ✅ | ✅ |
| RAG-based QA | ✅ | ✅ |
| Cloud LLM (Groq) | ❌ | ✅ |
| Local Storage | ✅ | ✅ |

<p align="right">(<a href="#nex_off---ai-powered-chatbot-with-offline-capabilities">⬆ Back to top</a>)</p>

## 🖥️ Frontend
- **Framework**: Electron.js
- **UI**: HTML5, CSS3, JavaScript (ES6+)
- **Libraries**:
  - Bootstrap 5.x - Responsive design
  - PDF.js - PDF rendering

## 🧠 System Architecture

NEX_OFF supports two distinct operational modes — **Offline** and **Online** — each with its own data pipeline and AI inference strategy.

---

### 📴 Offline Architecture

<p align="center">
  <img src="assets/offline_architecture.png" alt="NEX_OFF Offline Architecture" width="90%">
</p>
<p align="center"><i>Fully local pipeline — No internet or external API required. Query → Retrieve → Generate → Respond, entirely on-device using the local RAG engine and knowledge base.</i></p>

**Offline Workflow:**
1. User types a query in the Electron.js desktop app (`offline/index.html`)
2. Electron main process (`main.js`) spawns `offline/llm_model.py` directly via IPC (no Flask server)
3. Offline RAG engine (`offline/rag_engine.py`) tokenizes and normalizes the query
4. Knowledge retrieval searches `knowledge_processing/sentence_chunks.jsonl` (built from 153 JSON files in `knowledge/`)
5. Token overlap and fuzzy similarity scoring rank the best matching topic and sections
6. Formatted response is returned over stdout to the UI; chats are saved in `localStorage` — 100% on-device

---

### 🌐 Online Architecture

<p align="center">
  <img src="assets/online_architecture.png" alt="NEX_OFF Online Architecture" width="90%">
</p>
<p align="center"><i>Internet-connected pipeline — Uses Groq API for fast LLM inference via HTTPS. Recent conversation context and UI chat history remain stored locally.</i></p>

**Online Workflow:**
1. User selects Online Mode and types a query in the Electron.js desktop app (`online/online.html`)
2. Electron main process (`main.js`) spawns `online/gro.py` directly via IPC
3. `online/gro.py` loads `GROQ_API_KEY` / `GROQ_MODEL` from `.env`, attaches recent context from `online/chat_history.json`, and sends an HTTPS POST request to the **Groq Cloud Platform**
4. Groq returns the full JSON completion response (non-streaming)
5. Response processing cleans and formats the reply, handles errors, and saves the last 10 messages to `online/chat_history.json`
6. Final reply is displayed in the UI and saved in Electron `localStorage`

<p align="right">(<a href="#nex_off---ai-powered-chatbot-with-offline-capabilities">⬆ Back to top</a>)</p>

## ⚙️ Backend
- **Language**: Python 3.8+
- **Execution**: Python scripts spawned directly by Electron (`main.js` and `chat_with_pdf/pdf_chat.js`)
- **AI/ML**:
  - Offline RAG (`offline/llm_model.py`, `offline/rag_engine.py`)
  - Online LLM via Groq API (`online/gro.py`)
  - PDF Q&A via semantic chunking & SentenceTransformers (`chat_with_pdf/semantic_chunker.py`, `chat_with_pdf/rag_handler.py`)
- **Dependencies**:
  - `numpy`, `requests`, `sentence-transformers`, `tiktoken`, `pymupdf`

> Configure cloud LLM access by setting `GROQ_API_KEY` (and optional `GROQ_MODEL`, e.g., `llama-3.1-8b-instant`) in `.env` at the project root.

## 🚀 Getting Started

### Prerequisites
- Python 3.8 or higher
- Node.js 14+ and npm
- Git
- 8GB RAM (16GB recommended for large models)
- 2GB+ free disk space

### Installation
1. Clone the repository:
   ```bash
   git clone <repository-url>
   cd NEX_OFF
   ```

2. Set up Python environment:
   ```bash
   python -m venv .venv
   .venv\Scripts\activate  # On Windows
   pip install -r requirements.txt
   ```

3. Install Node.js dependencies:
   ```bash
   npm install
   ```

### Running the Application
Start the Electron desktop app (it automatically spawns the Python scripts for offline, online, and PDF chat):
```bash
npm start
```

## 📊 Results & Use Cases

- Ask questions from large PDFs without internet
- Fast local responses using RAG
- Accurate speech-to-text in offline mode
- Seamless switching between offline and online AI
- Ideal for research, academics, and private data analysis

<p align="right">(<a href="#nex_off---ai-powered-chatbot-with-offline-capabilities">⬆ Back to top</a>)</p>

## 🔒 Security & Privacy

- All PDF documents are processed and embedded locally
- Offline mode makes zero network requests
- `GROQ_API_KEY` is kept in a gitignored `.env` file (not hardcoded in source)
- Chat history and user accounts stay on the local machine (`localStorage`, `online/chat_history.json`, `users.json`)
- No third-party tracking or analytics

<p align="right">(<a href="#nex_off---ai-powered-chatbot-with-offline-capabilities">⬆ Back to top</a>)</p>

## 🚀 Future Enhancements

- 🔌 Fully local LLM integration (no cloud dependency)
- 🌍 Multi-language voice support
- 📊 Conversation analytics dashboard
- 🧠 Model fine-tuning using local knowledge base
- 🐧 Linux & macOS installer packages

<p align="right">(<a href="#nex_off---ai-powered-chatbot-with-offline-capabilities">⬆ Back to top</a>)</p>

## 🤝 Contributing
Contributions are welcome! Please follow these steps:
1. Fork the repository
2. Create your feature branch (`git checkout -b feature/AmazingFeature`)
3. Commit your changes (`git commit -m 'Add some AmazingFeature'`)
4. Push to the branch (`git push origin feature/AmazingFeature`)
5. Open a Pull Request

## 🙏 Acknowledgements
- [PDF.js](https://mozilla.github.io/pdf.js/) for PDF rendering
- [Bootstrap](https://getbootstrap.com/) for the UI components
- [SentenceTransformers](https://www.sbert.net/) for local PDF embeddings
- [Electron](https://www.electronjs.org/) for cross-platform desktop app
- [Groq](https://groq.com/) for fast cloud LLM inference

## 📜 License
Distributed under the MIT License. See `LICENSE` for more information.

---
*This project is maintained by Gudiwada Sruthi. For support, please open an issue in the repository.*
