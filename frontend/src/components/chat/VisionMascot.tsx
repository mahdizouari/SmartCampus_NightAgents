'use client';

import React from 'react';
import Image from 'next/image';
import { Sparkles, Volume2, Mic } from 'lucide-react';

export type VisionMascotState = 'idle' | 'listening' | 'thinking' | 'speaking' | 'celebrating';

interface VisionMascotProps {
  state?: VisionMascotState;
  size?: 'sm' | 'md' | 'lg';
  interactive?: boolean;
  className?: string;
}

const SIZE_MAP = {
  sm: {
    box: 'w-9 h-9',
    img: 'w-8 h-8',
    badge: 'w-3.5 h-3.5 -bottom-0.5 -right-0.5',
    icon: 'w-2 h-2',
  },
  md: {
    box: 'w-14 h-14',
    img: 'w-12 h-12',
    badge: 'w-5 h-5 -bottom-0.5 -right-0.5',
    icon: 'w-2.5 h-2.5',
  },
  lg: {
    box: 'w-24 h-24 sm:w-28 sm:h-28',
    img: 'w-20 h-20 sm:w-24 sm:h-24',
    badge: 'w-7 h-7 bottom-0 right-0',
    icon: 'w-3.5 h-3.5',
  },
} as const;

const STATE_LABEL: Record<VisionMascotState, string> = {
  idle: 'VISION prêt',
  listening: 'Écoute vocale…',
  thinking: 'Analyse en cours…',
  speaking: 'Réponse ancrée',
  celebrating: 'Orientation prête',
};

export const VisionMascot: React.FC<VisionMascotProps> = ({
  state = 'idle',
  size = 'md',
  interactive = true,
  className = '',
}) => {
  const dims = SIZE_MAP[size];

  const ringBorderColor =
    state === 'listening'
      ? 'border-red-400/70'
      : state === 'celebrating'
      ? 'border-amber-400/80'
      : state === 'thinking'
      ? 'border-blue-500/80'
      : state === 'speaking'
      ? 'border-emerald-400/80'
      : 'border-blue-200/80';

  return (
    <div
      className={`relative inline-flex items-center justify-center select-none ${
        interactive ? 'group cursor-pointer' : ''
      } ${className}`}
      title={STATE_LABEL[state]}
      aria-label={STATE_LABEL[state]}
    >
      {/* Ambient light-mode halo */}
      <div
        className={`absolute inset-0 rounded-full blur-md transition-all duration-500 ${
          state === 'listening'
            ? 'bg-red-400/25 scale-125'
            : state === 'thinking'
            ? 'bg-blue-500/25 scale-115'
            : state === 'celebrating'
            ? 'bg-amber-400/30 scale-120'
            : state === 'speaking'
            ? 'bg-emerald-400/25 scale-115'
            : 'bg-blue-400/15 group-hover:bg-blue-500/25 group-hover:scale-110'
        }`}
      />

      {/* Pulse ring during voice listening or speaking */}
      {(state === 'listening' || state === 'speaking') && (
        <span
          className={`absolute inset-0 rounded-full border-2 ${ringBorderColor} animate-vision-pulse`}
        />
      )}

      {/* Orbiting spinner arc while thinking */}
      {state === 'thinking' && (
        <span
          className="absolute -inset-1 rounded-full border-2 border-transparent border-t-[#1D4ED8] border-r-amber-400 animate-vision-orbit"
          aria-hidden="true"
        />
      )}

      {/* Main 3D porcelain & navy frame */}
      <div
        className={`relative ${dims.box} rounded-full bg-gradient-to-b from-white via-[#F8FAFC] to-blue-50/70 p-0.5 border border-slate-200/90 shadow-md shadow-slate-900/5 flex items-center justify-center overflow-hidden transition-transform duration-300 ${
          interactive ? 'group-hover:scale-105 group-hover:-rotate-2' : ''
        } ${
          size === 'lg'
            ? 'animate-vision-float'
            : state === 'thinking' || state === 'speaking'
            ? 'animate-vision-float-subtle'
            : ''
        }`}
      >
        <Image
          src="/images/vision-mascot-3d.jpg"
          alt="VISION — Assistant IA SmartCampus NAU"
          width={192}
          height={192}
          priority={size === 'lg'}
          className={`${dims.img} rounded-full object-cover object-center scale-105 mix-blend-multiply`}
          draggable={false}
        />
      </div>

      {/* Live state corner indicator */}
      <span
        className={`absolute ${dims.badge} rounded-full border-2 border-white shadow-xs flex items-center justify-center transition-colors duration-300 ${
          state === 'listening'
            ? 'bg-red-500 text-white'
            : state === 'thinking'
            ? 'bg-[#1D4ED8] text-white'
            : state === 'speaking'
            ? 'bg-emerald-500 text-white'
            : state === 'celebrating'
            ? 'bg-amber-500 text-white'
            : 'bg-emerald-500 text-white'
        }`}
      >
        {state === 'listening' ? (
          <Mic className={`${dims.icon} animate-pulse`} />
        ) : state === 'thinking' ? (
          <Sparkles className={`${dims.icon} animate-spin`} />
        ) : state === 'speaking' ? (
          <Volume2 className={dims.icon} />
        ) : state === 'celebrating' ? (
          <Sparkles className={dims.icon} />
        ) : (
          <span className="w-1.5 h-1.5 rounded-full bg-white" />
        )}
      </span>

      {/* Live animated audio equalizer bars on large listening mascot */}
      {size === 'lg' && state === 'listening' && (
        <div
          className="absolute -bottom-3 left-1/2 -translate-x-1/2 flex items-end gap-1 px-2.5 py-1 rounded-full bg-white border border-red-200 shadow-sm"
          aria-hidden="true"
        >
          <span
            className="w-1 h-3 rounded-full bg-red-500 origin-bottom"
            style={{ animation: 'vision-eq 0.7s ease-in-out infinite' }}
          />
          <span
            className="w-1 h-4 rounded-full bg-[#1D4ED8] origin-bottom"
            style={{ animation: 'vision-eq 0.55s ease-in-out 0.15s infinite' }}
          />
          <span
            className="w-1 h-3 rounded-full bg-amber-500 origin-bottom"
            style={{ animation: 'vision-eq 0.65s ease-in-out 0.3s infinite' }}
          />
        </div>
      )}
    </div>
  );
};
