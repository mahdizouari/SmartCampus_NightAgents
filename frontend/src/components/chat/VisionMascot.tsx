'use client';

import React, { useState } from 'react';
import { Sparkles, Volume2, Mic, GraduationCap, MessageSquareHeart } from 'lucide-react';

export type VisionMascotState = 'idle' | 'listening' | 'thinking' | 'speaking' | 'celebrating';

interface VisionMascotProps {
  state?: VisionMascotState;
  size?: 'sm' | 'md' | 'lg' | 'xl';
  interactive?: boolean;
  onClick?: () => void;
  className?: string;
}

const SIZE_MAP = {
  sm: {
    box: 'w-9 h-9',
    svg: 'w-8 h-8',
    badge: 'w-3.5 h-3.5 -bottom-0.5 -right-0.5',
    icon: 'w-2 h-2',
  },
  md: {
    box: 'w-14 h-14',
    svg: 'w-12 h-12',
    badge: 'w-5 h-5 -bottom-0.5 -right-0.5',
    icon: 'w-2.5 h-2.5',
  },
  lg: {
    box: 'w-24 h-24',
    svg: 'w-22 h-22',
    badge: 'w-6 h-6 bottom-0 right-0',
    icon: 'w-3 h-3',
  },
  xl: {
    box: 'w-28 h-28 sm:w-32 sm:h-32',
    svg: 'w-26 h-26 sm:w-30 sm:h-30',
    badge: 'w-7 h-7 bottom-0.5 right-0.5',
    icon: 'w-3.5 h-3.5',
  },
} as const;

const STATE_LABEL: Record<VisionMascotState, string> = {
  idle: 'VISION vous salue !',
  listening: 'Écoute vocale active…',
  thinking: 'Analyse en cours…',
  speaking: 'Réponse officielle prête',
  celebrating: 'Filières recommandées !',
};

export const VisionMascot: React.FC<VisionMascotProps> = ({
  state = 'idle',
  size = 'md',
  interactive = true,
  onClick,
  className = '',
}) => {
  const [nodding, setNodding] = useState(false);
  const dims = SIZE_MAP[size];
  const isLarge = size === 'lg' || size === 'xl';

  const triggerNod = () => {
    if (!interactive) return;
    setNodding(true);
    setTimeout(() => setNodding(false), 680);
    onClick?.();
  };

  const ringBorderColor =
    state === 'listening'
      ? 'border-red-400/75'
      : state === 'celebrating'
      ? 'border-[#E5AD06]/85'
      : state === 'thinking'
      ? 'border-[#1B4D9B]/85'
      : state === 'speaking'
      ? 'border-emerald-400/80'
      : 'border-blue-200/80';

  return (
    <div
      role={interactive && onClick ? 'button' : undefined}
      tabIndex={interactive && onClick ? 0 : undefined}
      onClick={interactive ? triggerNod : undefined}
      onKeyDown={
        interactive && onClick
          ? (e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                triggerNod();
              }
            }
          : undefined
      }
      className={`relative inline-flex items-center justify-center select-none ${
        interactive ? 'group cursor-pointer' : ''
      } ${className}`}
      title={STATE_LABEL[state]}
      aria-label={STATE_LABEL[state]}
    >
      {/* Ambient glow halo */}
      <div
        className={`absolute inset-0 rounded-full blur-md transition-all duration-500 ${
          state === 'listening'
            ? 'bg-red-400/30 scale-125'
            : state === 'thinking'
            ? 'bg-[#1B4D9B]/30 scale-115 animate-glow-breathe'
            : state === 'celebrating'
            ? 'bg-[#E5AD06]/35 scale-120'
            : state === 'speaking'
            ? 'bg-emerald-400/25 scale-115'
            : 'bg-[#1B4D9B]/20 group-hover:bg-[#E5AD06]/30 group-hover:scale-110'
        }`}
      />

      {/* Pulse ring during listening / speaking */}
      {(state === 'listening' || state === 'speaking') && (
        <span
          className={`absolute inset-0 rounded-full border-2 ${ringBorderColor} animate-vision-pulse`}
        />
      )}

      {/* Orbiting IIT cobalt & gold ring while thinking */}
      {state === 'thinking' && (
        <span
          className="absolute -inset-1 rounded-full border-2 border-transparent border-t-[#1B4D9B] border-r-[#E5AD06] animate-vision-orbit"
          aria-hidden="true"
        />
      )}

      {/* Glossy 3D Porcelain & IIT Blue Frame with Animated Waving/Smiling Vector Robot */}
      <div
        className={`relative ${dims.box} rounded-full bg-gradient-to-b from-white via-[#F8FAFC] to-blue-50/90 border-2 border-white shadow-xl shadow-[#0F2A5F]/15 flex items-center justify-center overflow-visible transition-transform duration-300 ${
          interactive ? 'group-hover:scale-105' : ''
        } ${
          nodding
            ? 'animate-robot-nod'
            : isLarge
            ? 'animate-vision-float'
            : state === 'thinking' || state === 'speaking'
            ? 'animate-vision-float-subtle'
            : ''
        }`}
      >
        <svg
          viewBox="0 0 120 120"
          className={`${dims.svg} overflow-visible drop-shadow-sm`}
          aria-hidden="true"
        >
          <defs>
            <linearGradient id="visionBodyGrad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#FFFFFF" />
              <stop offset="65%" stopColor="#EFF4FC" />
              <stop offset="100%" stopColor="#D7E4F8" />
            </linearGradient>
            <linearGradient id="visionNavyGrad" x1="0" y1="0" x2="1" y2="1">
              <stop offset="0%" stopColor="#1E56B0" />
              <stop offset="100%" stopColor="#0F2A5F" />
            </linearGradient>
            <linearGradient id="visionVisorGrad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#0B1F47" />
              <stop offset="100%" stopColor="#14326B" />
            </linearGradient>
            <linearGradient id="visionGoldGrad" x1="0" y1="0" x2="1" y2="1">
              <stop offset="0%" stopColor="#F5C32C" />
              <stop offset="100%" stopColor="#D99B04" />
            </linearGradient>
          </defs>

          {/* Soft floor shadow */}
          <ellipse cx="58" cy="108" rx="22" ry="4.5" fill="#0F2A5F" opacity="0.12" />

          {/* Glowing Gold Antenna */}
          <line
            x1="58"
            y1="22"
            x2="58"
            y2="12"
            stroke="url(#visionNavyGrad)"
            strokeWidth="3.5"
            strokeLinecap="round"
          />
          <circle
            cx="58"
            cy="10"
            r="5"
            fill="url(#visionGoldGrad)"
            className="animate-vision-antenna"
          />

          {/* Left Resting Arm */}
          <path
            d="M32 74 C22 76, 19 86, 25 91 C29 94, 34 89, 36 83"
            fill="url(#visionBodyGrad)"
            stroke="#CBD5E1"
            strokeWidth="2"
            strokeLinecap="round"
          />

          {/* Animated Waving Right Hand (waves hello on entry, idle, celebrating & hover!) */}
          <g
            className={
              state === 'idle' || state === 'celebrating' || state === 'speaking'
                ? 'animate-vision-wave'
                : ''
            }
          >
            <path
              d="M82 72 C93 66, 102 55, 104 45 C105 40, 100 37, 96 41 C92 46, 88 55, 81 63"
              fill="url(#visionBodyGrad)"
              stroke="#CBD5E1"
              strokeWidth="2"
              strokeLinecap="round"
            />
            {/* Friendly waving palm + gold wrist ring */}
            <circle cx="96" cy="48" r="3.2" fill="url(#visionGoldGrad)" />
            <circle cx="103" cy="40" r="6.2" fill="url(#visionBodyGrad)" stroke="#CBD5E1" strokeWidth="1.8" />
          </g>

          {/* Rounded Porcelain Torso with IIT Blue & Gold Collar */}
          <rect
            x="35"
            y="67"
            width="46"
            height="33"
            rx="16"
            fill="url(#visionBodyGrad)"
            stroke="#CBD5E1"
            strokeWidth="2"
          />
          {/* Gold collar accent */}
          <path
            d="M42 70 Q58 77 74 70"
            fill="none"
            stroke="url(#visionGoldGrad)"
            strokeWidth="3.2"
            strokeLinecap="round"
          />
          {/* Chest NAU/IIT Emblem Dot */}
          <circle cx="58" cy="84" r="5" fill="url(#visionNavyGrad)" />
          <circle cx="58" cy="84" r="2.2" fill="#38BDF8" />

          {/* Ear Pods (IIT Royal Blue) */}
          <rect x="21" y="39" width="7" height="17" rx="3.5" fill="url(#visionNavyGrad)" />
          <rect x="88" y="39" width="7" height="17" rx="3.5" fill="url(#visionNavyGrad)" />

          {/* Glossy 3D Head Shell */}
          <rect
            x="26"
            y="22"
            width="64"
            height="48"
            rx="22"
            fill="url(#visionBodyGrad)"
            stroke="#CBD5E1"
            strokeWidth="2"
          />
          {/* Top glossy highlight */}
          <ellipse cx="52" cy="28" rx="16" ry="3.2" fill="#FFFFFF" opacity="0.9" />

          {/* Dark Navy Glass Face Visor */}
          <rect x="33" y="31" width="50" height="30" rx="13" fill="url(#visionVisorGrad)" />

          {/* Expressive Animated Eyes + Smiling Mouth */}
          {state === 'listening' ? (
            /* Audio equalizer bars inside visor while listening */
            <g>
              <rect x="44" y="40" width="4.5" height="12" rx="2.2" fill="#38BDF8" />
              <rect x="52" y="36" width="4.5" height="20" rx="2.2" fill="#F5C32C" />
              <rect x="60" y="38" width="4.5" height="16" rx="2.2" fill="#38BDF8" />
              <rect x="68" y="41" width="4.5" height="10" rx="2.2" fill="#60A5FA" />
            </g>
          ) : state === 'thinking' ? (
            /* Curious thinking eyes */
            <g>
              <circle cx="47" cy="44" r="4.5" fill="#38BDF8" />
              <circle cx="69" cy="44" r="4.5" fill="#F5C32C" />
              <path
                d="M52 54 Q58 52 64 54"
                fill="none"
                stroke="#93C5FD"
                strokeWidth="2.4"
                strokeLinecap="round"
              />
            </g>
          ) : (
            /* Happy blinking glowing eyes + warm smile */
            <g>
              <g className="animate-vision-blink">
                <ellipse cx="47" cy="44" rx="4.6" ry="5.4" fill="#38BDF8" />
                <circle cx="45.6" cy="42.2" r="1.5" fill="#FFFFFF" />
                <ellipse cx="69" cy="44" rx="4.6" ry="5.4" fill="#38BDF8" />
                <circle cx="67.6" cy="42.2" r="1.5" fill="#FFFFFF" />
              </g>
              {/* Soft warm cheek blush */}
              <ellipse cx="39" cy="50" rx="3" ry="1.6" fill="#F5C32C" opacity="0.45" />
              <ellipse cx="77" cy="50" rx="3" ry="1.6" fill="#F5C32C" opacity="0.45" />
              {/* Friendly smiling mouth */}
              <path
                d="M50 51.5 Q58 58 66 51.5"
                fill="none"
                stroke="#38BDF8"
                strokeWidth="2.8"
                strokeLinecap="round"
              />
            </g>
          )}
        </svg>
      </div>

      {/* Live state corner indicator */}
      <span
        className={`absolute ${dims.badge} rounded-full border-2 border-white shadow-xs flex items-center justify-center transition-colors duration-300 ${
          state === 'listening'
            ? 'bg-red-500 text-white'
            : state === 'thinking'
            ? 'bg-[#1B4D9B] text-white'
            : state === 'speaking'
            ? 'bg-emerald-500 text-white'
            : state === 'celebrating'
            ? 'bg-[#E5AD06] text-[#0F172A]'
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
          <GraduationCap className={dims.icon} />
        ) : (
          <span className="w-1.5 h-1.5 rounded-full bg-white" />
        )}
      </span>
    </div>
  );
};

const ROBOT_TIPS = [
  'Astuce : écrivez en Français, العربية, Derja ou Arabizi librement !',
  '3aslema ! Posez vos questions sur IIT, ISB et ISA.',
  'Mode Visiteur libre : zéro compte requis pour découvrir les filières.',
  'Utilisez le micro pour poser votre question à la voix.',
];

export const VisionCompanionCard: React.FC<{
  state: VisionMascotState;
  onPromptSelect?: (prompt: string) => void;
}> = ({ state, onPromptSelect }) => {
  const [tipIndex, setTipIndex] = useState(0);

  const cycleTip = () => {
    setTipIndex((prev) => (prev + 1) % ROBOT_TIPS.length);
  };

  const bubbleText =
    state === 'thinking'
      ? 'Je consulte le catalogue et les sources officielles NAU…'
      : state === 'listening'
      ? 'Je vous écoute… Parlez naturellement !'
      : state === 'speaking'
      ? 'Voici ma réponse ancrée avec les sources officielles.'
      : state === 'celebrating'
      ? 'Parcours recommandés prêts !'
      : ROBOT_TIPS[tipIndex];

  return (
    <div className="rounded-2xl bg-gradient-to-b from-blue-50/80 via-white to-white border border-blue-200/70 p-4 shadow-xs space-y-3">
      <div className="flex items-center justify-between">
        <span className="text-[11px] font-bold uppercase tracking-wider text-[#1B4D9B] flex items-center gap-1.5">
          <Sparkles className="w-3.5 h-3.5 text-[#E5AD06]" />
          Compagnon VISION
        </span>
      </div>
      <div className="flex flex-col items-center py-2">
        <VisionMascot state={state} size="xl" interactive onClick={cycleTip} />
        <button
          type="button"
          onClick={cycleTip}
          className="mt-3 text-[10px] font-semibold text-slate-400 hover:text-[#1B4D9B] transition-colors flex items-center gap-1"
        >
          <MessageSquareHeart className="w-3 h-3" />
          <span>Changer d’astuce</span>
        </button>
      </div>
      <div className="p-3 rounded-xl bg-white border border-slate-200/80 text-xs text-slate-700 leading-relaxed">
        {bubbleText}
      </div>
      {onPromptSelect && (
        <button
          type="button"
          onClick={() =>
            onPromptSelect('Quels sont les prérequis pour intégrer le Cycle Ingénieur à l’IIT ?')
          }
          className="w-full py-1.5 px-3 rounded-xl bg-blue-50 hover:bg-[#1B4D9B] text-[#1B4D9B] hover:text-white border border-blue-200/80 text-[11px] font-semibold transition-all"
        >
          Conditions d’accès IIT →
        </button>
      )}
    </div>
  );
};
