import { notFound } from 'next/navigation';
import ReportDetail from '@/components/ReportDetail';

export default async function ReportPage({ params }: { params: Promise<{ period: string }> }) {
  const { period } = await params;
  if (!/^\d{4}-(W\d{2}|\d{2})$/.test(period)) notFound();
  return <ReportDetail period={period} />;
}
