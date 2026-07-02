import React from 'react'

class ErrorBoundary extends React.Component {
  constructor(props) {
    super(props)
    this.state = {
      error: null,
      eventError: null
    }
    this.handleWindowError = this.handleWindowError.bind(this)
    this.handleUnhandledRejection = this.handleUnhandledRejection.bind(this)
  }

  static getDerivedStateFromError(error) {
    return { error }
  }

  componentDidCatch(error, errorInfo) {
    this.setState({
      error: {
        message: error?.message || String(error || 'Erreur inconnue'),
        stack: errorInfo?.componentStack || error?.stack || ''
      }
    })
  }

  componentDidMount() {
    window.addEventListener('error', this.handleWindowError)
    window.addEventListener('unhandledrejection', this.handleUnhandledRejection)
  }

  componentWillUnmount() {
    window.removeEventListener('error', this.handleWindowError)
    window.removeEventListener('unhandledrejection', this.handleUnhandledRejection)
  }

  handleWindowError(event) {
    const message = event?.error?.message || event?.message || 'Erreur JavaScript non capturee'
    const stack = event?.error?.stack || ''
    this.setState({ eventError: { message, stack } })
  }

  handleUnhandledRejection(event) {
    const reason = event?.reason
    const message = reason?.message || String(reason || 'Promesse rejetee sans gestionnaire')
    const stack = reason?.stack || ''
    this.setState({ eventError: { message, stack } })
  }

  render() {
    const failure = this.state.eventError || this.state.error
    if (failure) {
      return (
        <div style={{ minHeight: '100vh', padding: 24, background: '#f8fafc', color: '#0f172a' }}>
          <div style={{ maxWidth: 980, margin: '0 auto', background: '#ffffff', border: '1px solid #fecaca', borderRadius: 16, padding: 20, boxShadow: '0 18px 40px rgba(15, 23, 42, 0.08)' }}>
            <h1 style={{ marginBottom: 12, fontSize: 24 }}>Erreur frontend detectee</h1>
            <p style={{ marginBottom: 12, color: '#991b1b', fontWeight: 700 }}>{failure.message}</p>
            {failure.stack ? (
              <pre style={{ whiteSpace: 'pre-wrap', overflowX: 'auto', background: '#0f172a', color: '#e2e8f0', padding: 16, borderRadius: 12, fontSize: 12 }}>
                {failure.stack}
              </pre>
            ) : null}
            <div style={{ marginTop: 16, display: 'flex', gap: 12 }}>
              <button type="button" onClick={() => window.location.reload()}>
                Recharger la page
              </button>
              <button type="button" onClick={() => this.setState({ error: null, eventError: null })}>
                Fermer le message
              </button>
            </div>
          </div>
        </div>
      )
    }

    return this.props.children
  }
}

export default ErrorBoundary