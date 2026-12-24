import React, { useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useAuth } from '../context/AuthContext';
import { Shield, KeyRound } from 'lucide-react';

export const Login = () => {
  const [isRegister, setIsRegister] = useState(false);
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [email, setEmail] = useState('');
  const [fullName, setFullName] = useState('');
  const [error, setError] = useState('');

  const { login, register } = useAuth();
  const navigate = useNavigate();

  const handleSubmit = async (e) => {
    e.preventDefault();
    setError('');
    try {
      if (isRegister) {
        const u = await register(email, username, password, fullName);
        if (u && !u.onboarding_completed) {
          navigate('/onboarding');
        } else {
          navigate('/dashboard');
        }
      } else {
        const u = await login(username, password);
        if (u && !u.onboarding_completed) {
          navigate('/onboarding');
        } else {
          navigate('/dashboard');
        }
      }
    } catch (err) {
      setError(err.response?.data?.detail || 'Authentication failed');
    }
  };

  return (
    <div className="crt-overlay" style={{ minHeight: '100vh', display: 'flex', alignItems: 'center', justifyContent: 'center', padding: '20px' }}>
      <div style={{ maxWidth: '440px', width: '100%', margin: '0 auto' }}>
        <div className="hud-card" style={{ padding: '36px' }}>
          
          <div style={{ textAlign: 'center', marginBottom: '28px' }}>
            <div style={{ display: 'inline-flex', padding: '12px', background: 'rgba(6, 182, 212, 0.15)', border: '1px solid var(--hud-cyan)', borderRadius: '8px', marginBottom: '12px' }}>
              <Shield size={36} color="var(--hud-cyan)" />
            </div>
            <h2 style={{ fontFamily: 'var(--font-hud)', fontSize: '22px', letterSpacing: '2px', color: 'var(--text-main)', margin: '0 0 4px' }}>
              PHYLAX SURVEILLANCE
            </h2>
            <div style={{ fontFamily: 'var(--font-mono)', fontSize: '12px', color: 'var(--hud-cyan)', letterSpacing: '1px', fontWeight: 600 }}>
              Detect. Alert. Protect.
            </div>
            <p style={{ fontSize: '11px', color: 'var(--text-dim)', marginTop: '6px' }}>
              General-Purpose AI Camera Surveillance Platform
            </p>
          </div>

          {error && (
            <div style={{ background: 'rgba(239, 68, 68, 0.2)', border: '1px solid var(--hud-red)', padding: '10px 14px', borderRadius: '4px', color: '#fff', fontSize: '13px', marginBottom: '20px' }}>
              ⚠️ {error}
            </div>
          )}

          <form onSubmit={handleSubmit}>
            {isRegister && (
              <>
                <div style={{ marginBottom: '16px' }}>
                  <label style={{ display: 'block', fontFamily: 'var(--font-mono)', fontSize: '12px', color: 'var(--text-dim)', marginBottom: '6px' }}>OFFICER FULL NAME</label>
                  <input
                    type="text"
                    value={fullName}
                    onChange={(e) => setFullName(e.target.value)}
                    placeholder="Officer Full Name"
                    required
                    style={{ width: '100%', padding: '12px', background: 'rgba(0,0,0,0.5)', border: '1px solid var(--hud-panel-border)', borderRadius: '4px', color: '#fff', outline: 'none' }}
                  />
                </div>
                <div style={{ marginBottom: '16px' }}>
                  <label style={{ display: 'block', fontFamily: 'var(--font-mono)', fontSize: '12px', color: 'var(--text-dim)', marginBottom: '6px' }}>COMMAND EMAIL</label>
                  <input
                    type="email"
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    placeholder="officer@organization.com"
                    required
                    style={{ width: '100%', padding: '12px', background: 'rgba(0,0,0,0.5)', border: '1px solid var(--hud-panel-border)', borderRadius: '4px', color: '#fff', outline: 'none' }}
                  />
                </div>
              </>
            )}

            <div style={{ marginBottom: '16px' }}>
              <label style={{ display: 'block', fontFamily: 'var(--font-mono)', fontSize: '12px', color: 'var(--text-dim)', marginBottom: '6px' }}>USERNAME / CALLSIGN</label>
              <input
                type="text"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder="Enter username or email"
                required
                style={{ width: '100%', padding: '12px', background: 'rgba(0,0,0,0.5)', border: '1px solid var(--hud-panel-border)', borderRadius: '4px', color: '#fff', outline: 'none' }}
              />
            </div>

            <div style={{ marginBottom: '24px' }}>
              <label style={{ display: 'block', fontFamily: 'var(--font-mono)', fontSize: '12px', color: 'var(--text-dim)', marginBottom: '6px' }}>SECURITY PASSCODE</label>
              <input
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="Enter password"
                required
                style={{ width: '100%', padding: '12px', background: 'rgba(0,0,0,0.5)', border: '1px solid var(--hud-panel-border)', borderRadius: '4px', color: '#fff', outline: 'none' }}
              />
            </div>

            <button type="submit" className="cmd-btn cmd-btn-primary" style={{ width: '100%', justifyContent: 'center', marginBottom: '16px', padding: '12px' }}>
              <KeyRound size={16} /> {isRegister ? 'REGISTER & BEGIN ONBOARDING' : 'LOGIN TO PHYLAX'}
            </button>
          </form>

          <div style={{ marginTop: '20px', textAlign: 'center' }}>
            <button
              type="button"
              onClick={() => setIsRegister(!isRegister)}
              style={{ background: 'none', border: 'none', color: 'var(--hud-cyan)', cursor: 'pointer', fontFamily: 'var(--font-mono)', fontSize: '12px' }}
            >
              {isRegister ? 'Already have credentials? Login here' : 'New to Phylax? Register here'}
            </button>
          </div>

        </div>
      </div>
    </div>
  );
};
