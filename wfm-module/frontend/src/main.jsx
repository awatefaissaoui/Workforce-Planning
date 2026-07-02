import React from 'react'
import { createRoot } from 'react-dom/client'
import ErrorBoundary from './ErrorBoundary'
import './styles.css'

const root = createRoot(document.getElementById('root'))

function renderLoadFailure(error) {
  root.render(
    <div style={{ minHeight: '100vh', padding: 24, background: '#f8fafc', color: '#0f172a' }}>
      <div style={{ maxWidth: 980, margin: '0 auto', background: '#ffffff', border: '1px solid #fecaca', borderRadius: 16, padding: 20, boxShadow: '0 18px 40px rgba(15, 23, 42, 0.08)' }}>
        <h1 style={{ marginBottom: 12, fontSize: 24 }}>Erreur chargement frontend</h1>
        <p style={{ marginBottom: 12, color: '#991b1b', fontWeight: 700 }}>
          {error?.message || String(error || 'Erreur inconnue')}
        </p>
        {error?.stack ? (
          <pre style={{ whiteSpace: 'pre-wrap', overflowX: 'auto', background: '#0f172a', color: '#e2e8f0', padding: 16, borderRadius: 12, fontSize: 12 }}>
            {error.stack}
          </pre>
        ) : null}
      </div>
    </div>
  )
}

import('./App')
  .then(({ default: App }) => {
    root.render(
      <ErrorBoundary>
        <App />
      </ErrorBoundary>
    )
  })
  .catch((error) => {
    console.error('App module load failed', error)
    renderLoadFailure(error)
  })
