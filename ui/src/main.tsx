import React from 'react';
import ReactDOM from 'react-dom/client';
import App from './App';
import { AutomationConsole } from './pages/AutomationConsole';
import './styles.css';

ReactDOM.createRoot(document.getElementById('root') as HTMLElement).render(
  <React.StrictMode>
    {location.pathname === '/console' ? <AutomationConsole /> : <App />}
  </React.StrictMode>
);
