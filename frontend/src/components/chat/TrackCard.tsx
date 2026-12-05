import React from 'react';
import { TrackRecommendation } from '@/types';
import { ArrowRight, Check, Sparkles } from 'lucide-react';

interface TrackCardProps {
  recommendation: TrackRecommendation;
  onSelect?: (track: TrackRecommendation) => void;
}

const SCHOOL_BADGE: Record<string, string> = {
  IIT: 'bg-blue-50 text-[#1D4ED8] border-blue-200',
  ISB: 'bg-teal-50 text-[#0F766E] border-teal-200',
  ISA: 'bg-amber-50 text-[#D97706] border-amber-200',
};

export const TrackCard: React.FC<TrackCardProps> = ({ recommendation, onSelect }) => {
  const schoolBadgeClass =
    SCHOOL_BADGE[recommendation.school?.toUpperCase()] ||
    'bg-slate-100 text-slate-700 border-slate-200';

  return (
    <div className="bg-white rounded-2xl border border-slate-200/90 p-4 shadow-xs hover:border-blue-300 hover:shadow-md hover:-translate-y-0.5 transition-all duration-200 flex flex-col justify-between">
      <div>
        <div className="flex items-center justify-between gap-2 mb-2.5">
          <span
            className={`px-2.5 py-0.5 text-[11px] font-bold rounded-full border ${schoolBadgeClass}`}
          >
            {recommendation.school}
          </span>
          <div className="inline-flex items-center gap-1 text-emerald-700 text-[11px] font-bold bg-emerald-50 px-2.5 py-0.5 rounded-full border border-emerald-200/80">
            <Sparkles className="w-3 h-3 text-emerald-600" />
            <span>{recommendation.compatibilityScore}%</span>
          </div>
        </div>

        <h4 className="font-bold text-[#0F172A] text-sm mb-1.5 leading-snug">
          {recommendation.trackName}
        </h4>

        <p className="text-xs text-slate-600 mb-3 leading-relaxed">
          {recommendation.justification}
        </p>

        {recommendation.matchingStrengths.length > 0 && (
          <div className="flex flex-wrap gap-1.5 mb-3">
            {recommendation.matchingStrengths.map((s, idx) => (
              <span
                key={idx}
                className="inline-flex items-center gap-1 text-[11px] bg-slate-50 text-slate-700 px-2 py-0.5 rounded-lg border border-slate-200/70"
              >
                <Check className="w-3 h-3 text-[#1D4ED8]" />
                {s}
              </span>
            ))}
          </div>
        )}
      </div>

      <button
        type="button"
        onClick={() => onSelect?.(recommendation)}
        className="w-full mt-1 py-2 px-3 bg-slate-50 hover:bg-[#0F2A5F] hover:text-white text-[#0F2A5F] border border-slate-200 hover:border-[#0F2A5F] rounded-xl text-xs font-semibold flex items-center justify-center gap-1.5 transition-all group"
      >
        <span>Retenir cette formation</span>
        <ArrowRight className="w-3.5 h-3.5 group-hover:translate-x-0.5 transition-transform" />
      </button>
    </div>
  );
};

