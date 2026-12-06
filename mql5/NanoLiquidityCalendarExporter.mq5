//+------------------------------------------------------------------+
//| NanoLiquidityCalendarExporter.mq5                                |
//| Adaptador opcional MQL5 para exportar Calendario Económico MT5   |
//| y sesiones reales de negociación (SymbolInfoSessionTrade) a JSON.|
//+------------------------------------------------------------------+
#property copyright "NanoLabs"
#property version   "1.00"

input int InpRefreshSeconds = 300; // Intervalo de actualización (segundos)

void OnInit()
{
   EventSetTimer(InpRefreshSeconds);
   ExportCalendarAndSessions();
}

void OnDeinit(const int reason)
{
   EventKillTimer();
}

void OnTimer()
{
   ExportCalendarAndSessions();
}

string EscapeJson(string s)
{
   StringReplace(s, "\\", "\\\\");
   StringReplace(s, "\"", "\\\"");
   return s;
}

void ExportCalendarAndSessions()
{
   datetime now_srv = TimeTradeServer();
   datetime from_dt = now_srv - 24 * 3600;
   datetime to_dt   = now_srv + 7 * 24 * 3600;

   MqlCalendarValue values[];
   if(CalendarValueHistory(values, from_dt, to_dt))
   {
      int fh = FileOpen("nanoliquidity_calendar.json", FILE_WRITE|FILE_TXT|FILE_ANSI, 0, CP_UTF8);
      if(fh != INVALID_HANDLE)
      {
         string json = StringFormat("{\"generated_utc\": %I64d, \"coverage_start_utc\": %I64d, \"coverage_end_utc\": %I64d, \"events\": [",
                                    (long)TimeGMT(), (long)(TimeGMT() - 3600), (long)(TimeGMT() + 6 * 24 * 3600));
         bool first = true;
         for(int i = 0; i < ArraySize(values); i++)
         {
            MqlCalendarEvent ev;
            MqlCalendarCountry ct;
            if(!CalendarEventById(values[i].event_id, ev)) continue;
            if(!CalendarCountryById(ev.country_id, ct)) continue;
            string imp = "Low";
            if(ev.importance == CALENDAR_IMPORTANCE_HIGH) imp = "High";
            else if(ev.importance == CALENDAR_IMPORTANCE_MODERATE) imp = "Medium";
            else if(ev.type == CALENDAR_TYPE_HOLIDAY) imp = "Holiday";

            if(!first) json += ",";
            first = false;
            MqlDateTime mdt;
            TimeToStruct(values[i].time, mdt);
            string iso = StringFormat("%04d-%02d-%02dT%02d:%02d:%02dZ",
                                      mdt.year, mdt.mon, mdt.day, mdt.hour, mdt.min, mdt.sec);
            json += StringFormat("{\"title\":\"%s\",\"country\":\"%s\",\"impact\":\"%s\",\"date\":\"%s\"}",
                                 EscapeJson(ev.name), EscapeJson(ct.currency), imp, iso);
         }
         json += "]}";
         FileWriteString(fh, json);
         FileClose(fh);
      }
   }

   // Exportar sesiones de trade de XAUUSD y NAS100
   int fhs = FileOpen("nanoliquidity_sessions.json", FILE_WRITE|FILE_TXT|FILE_ANSI, 0, CP_UTF8);
   if(fhs != INVALID_HANDLE)
   {
      string syms[2] = {"XAUUSD", "NAS100"};
      string sjson = "{\"symbols\":{";
      for(int s = 0; s < 2; s++)
      {
         if(s > 0) sjson += ",";
         sjson += "\"" + syms[s] + "\":{";
         bool firstDay = true;
         for(int d = 0; d < 7; d++)
         {
            datetime s_from, s_to, last_to = 0;
            uint idx = 0;
            while(SymbolInfoSessionTrade(syms[s], (ENUM_DAY_OF_WEEK)d, idx, s_from, s_to))
            {
               if(s_to > last_to) last_to = s_to;
               idx++;
            }
            if(last_to > 0)
            {
               int total_min = (int)(last_to % 86400) / 60;
               int hh = total_min / 60;
               int mm = total_min % 60;
               if(!firstDay) sjson += ",";
               firstDay = false;
               sjson += StringFormat("\"%d\":\"%02d:%02d\"", d, hh, mm);
            }
         }
         sjson += "}";
      }
      sjson += "}}";
      FileWriteString(fhs, sjson);
      FileClose(fhs);
   }
}
//+------------------------------------------------------------------+
