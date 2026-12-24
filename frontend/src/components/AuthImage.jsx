import React, { useEffect, useState } from 'react';
import api from '../services/api';

export const AuthImage = ({ src, alt, className, style, onClick, fallbackSrc = null }) => {
  const [objectUrl, setObjectUrl] = useState(null);

  useEffect(() => {
    let active = true;
    let createdUrl = null;

    if (!src) {
      setObjectUrl(null);
      return undefined;
    }

    api
      .get(src, { responseType: 'blob' })
      .then((res) => {
        if (!active) return;
        createdUrl = URL.createObjectURL(res.data);
        setObjectUrl(createdUrl);
      })
      .catch(() => {
        if (active) setObjectUrl(null);
      });

    return () => {
      active = false;
      if (createdUrl) {
        URL.revokeObjectURL(createdUrl);
      }
    };
  }, [src]);

  const resolvedSrc = objectUrl || fallbackSrc;
  if (!resolvedSrc) {
    return (
      <div
        className={className}
        style={{
          ...style,
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'center',
          background: 'rgba(15, 23, 42, 0.9)',
          color: 'var(--text-dim)',
          fontFamily: 'var(--font-mono)',
          fontSize: '11px',
        }}
        onClick={onClick}
      >
        PREVIEW UNAVAILABLE
      </div>
    );
  }

  return <img src={resolvedSrc} alt={alt} className={className} style={style} onClick={onClick} />;
};
