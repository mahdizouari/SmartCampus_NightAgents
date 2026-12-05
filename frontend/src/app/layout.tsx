import type { Metadata } from 'next';
import { JetBrains_Mono, Noto_Sans_Arabic, Plus_Jakarta_Sans } from 'next/font/google';
import { LanguageProvider } from '@/lib/i18n';
import './globals.css';

const jakartaSans = Plus_Jakarta_Sans({
  variable: '--font-sans',
  subsets: ['latin'],
  weight: ['400', '500', '600', '700', '800'],
});

const notoArabic = Noto_Sans_Arabic({
  variable: '--font-arabic',
  subsets: ['arabic'],
  weight: ['400', '500', '600', '700'],
});

const jetbrainsMono = JetBrains_Mono({
  variable: '--font-mono',
  subsets: ['latin'],
  weight: ['400', '500', '600'],
});

export const metadata: Metadata = {
  title: 'SmartCampus AI — Orientation & Admission IIT · ISB · ISA',
  description:
    'Assistant intelligent multilingue (FR · العربية · Derja · Arabizi) et multimodal d’orientation et d’admission universitaire — Groupe NAU Sfax.',
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html
      lang="fr"
      className={`light ${jakartaSans.variable} ${notoArabic.variable} ${jetbrainsMono.variable} h-full antialiased`}
    >
      <body className="min-h-full bg-[#F8FAFC] text-[#0F172A] font-sans selection:bg-blue-100 selection:text-[#0F2A5F]">
        <LanguageProvider>{children}</LanguageProvider>
      </body>
    </html>
  );
}
