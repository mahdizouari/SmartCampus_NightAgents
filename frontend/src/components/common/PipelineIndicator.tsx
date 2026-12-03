import React from 'react';
import { CandidateStatus } from '@/types';
import { Check } from 'lucide-react';

interface PipelineIndicatorProps {
  currentStatus: CandidateStatus;
}

export const PipelineIndicator: React.FC<PipelineIndicatorProps> = ({ currentStatus }) => {
  const getPhaseNumber = (status: CandidateStatus): number => {
    switch (status) {
      case 'ANONYMOUS':
      case 'PROFILING':
      case 'ELIGIBLE':
      case 'INELIGIBLE':
      case 'ORIENTED':
        return 1;
      case 'AUTHENTICATED':
      case 'PREINSCRIBED':
      case 'QCM_DONE':
        return 2;
      case 'SCHEDULED':
      case 'DORMANT':
      case 'ESCALATED':
        return 3;
      case 'INTERVIEWED':
      case 'ADMITTED':
      case 'WAITLIST':
      case 'REJECTED':
      case 'WITHDRAWN':
        return 4;
      default:
        return 1;
    }
  };

  const currentPhase = getPhaseNumber(currentStatus);

  const phases = [
    { num: 1, title: 'Orientation' },
    { num: 2, title: 'Dossier & Relevé' },
    { num: 3, title: 'Entretien' },
    { num: 4, title: 'Validation NAU' },
  ];

  return (
    <div className="bg-white/80 backdrop-blur-xs border-b border-slate-200/80 py-2 px-4 flex-shrink-0">
      <div className="max-w-3xl mx-auto flex items-center justify-between gap-2 overflow-x-auto scrollbar-none">
        {phases.map((p, idx) => {
          const isActive = currentPhase === p.num;
          const isDone = currentPhase > p.num;

          return (
            <React.Fragment key={p.num}>
              <div className="flex items-center gap-1.5 flex-shrink-0">
                <span
                  className={`w-5 h-5 rounded-full flex items-center justify-center text-[10px] font-bold transition-all ${
                    isActive
                      ? 'bg-[#0F2A5F] text-white ring-4 ring-blue-500/15'
                      : isDone
                      ? 'bg-emerald-600 text-white'
                      : 'bg-slate-200/80 text-slate-500'
                  }`}
                >
                  {isDone ? <Check className="w-3 h-3" /> : p.num}
                </span>
                <span
                  className={`text-xs whitespace-nowrap transition-colors ${
                    isActive
                      ? 'font-bold text-[#0F2A5F]'
                      : isDone
                      ? 'font-semibold text-emerald-700'
                      : 'font-medium text-slate-400'
                  }`}
                >
                  {p.title}
                </span>
              </div>

              {idx < phases.length - 1 && (
                <div
                  className={`h-px flex-1 min-w-[16px] transition-colors ${
                    currentPhase > p.num ? 'bg-emerald-300' : 'bg-slate-200'
                  }`}
                />
              )}
            </React.Fragment>
          );
        })}
      </div>
    </div>
  );
};
