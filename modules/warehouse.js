"use strict";
/* ---------- Склад ---------- */
function stockEntries(){
  return Object.entries(effectiveStock());
}
function stockIndex(stock){
  const keys=new Map();
  for(const [name,entry] of Object.entries(stock)){
    const key=receiveKey(name);
    keys.set(key,keys.has(key)?null:{name,unit:receiveUnit(entry.unit)});
  }
  return keys;
}
function effectiveStock(asOf=""){
  const stock={...S.data.stock};
  const keys=stockIndex(stock);
  const invoices=new Map(S.data.invoices.map(invoice=>[invoice.id,invoice]));
  const snapshotDate=S.sec.stock.docs.rest?.res?.snapshot?.date||"";
  for(const receipt of S.data.receipts){
    if(asOf&&receipt.date>asOf)continue;
    if(!barWarehouse(receipt.warehouse)||(snapshotDate&&receipt.date<=snapshotDate))continue;
    for(const [lineIndex,row] of receipt.rows.entries()){
      const key=receiveKey(row.pos);
      const item=keys.get(key);
      if(keys.has(key)&&(!item||item.unit!==receiveUnit(row.unit)))continue;
      const name=item?.name||row.pos;
      if(Object.hasOwn(S.data.stock,name)&&S.data.stock[name].countDate>=receipt.date)continue;
      const previous=Object.hasOwn(stock,name)?num(stock[name].qty):0;
      // Value is reconstructible only for positions consisting entirely of
      // these receipts. Never impute a value to a historical stock snapshot.
      const prior=Object.hasOwn(stock,name)?stock[name]:null, receiptOnly=!Object.hasOwn(S.data.stock,name);
      const inv=invoices.get(receipt.invoiceId), source=inv?.rows?.[row.sourceLine??lineIndex];
      const original=source&&receiveKey(source.pos)===receiveKey(row.pos)&&receiveUnit(source.unit)===receiveUnit(row.unit)&&source.qty===row.qty?source:null;
      const sum=readNumber(row.sum??original?.sum),p=invoicePack(original||row);
      const value=receiptOnly&&Number.isFinite(sum)&&sum>=0&&(!prior||Number.isFinite(prior.receiptValue))?(prior?.receiptValue||0)+sum:undefined;
      const physical=receiptOnly&&p&&(!prior||prior.physicalUnit===p.baseUnit)?(prior?.physicalQty||0)+p.baseQty:undefined;
      Object.defineProperty(stock,name,{value:{qty:previous+row.qty,unit:row.unit,...(value!==undefined?{receiptValue:value}:{}),...(physical!==undefined?{physicalQty:physical,physicalUnit:p.baseUnit}:{})},enumerable:true,writable:true,configurable:true});
      keys.set(key,{name,unit:receiveUnit(row.unit)});
    }
  }
  return stock;
}
function prepareReceipt(invoice,automatic=false){
    if(automatic&&invoice.manualReceipt)throw new Error("Подтвердите приход в реестре накладных.");
    if(!invoice||isDemo())throw new Error("Приход доступен только для своего бара.");
    if(invoice.receiptAt||invoice.status==="проведена"||S.data.receipts.some(record=>record.invoiceId===invoice.id))
      throw new Error("Накладная уже проведена. Остаток сохранён без изменений.");
    if(!invoice.number||!invoice.supplier||!invoice.date||parseDate(invoice.date)!==invoice.date)
      throw new Error("Для прихода нужны поставщик, номер и дата накладной.");
    const address=String(S.venue.address||"").trim(),delivery=String(invoice.deliveryAddress||"").trim();
    if(automatic&&(!address||!delivery||!addressKey(address)||addressKey(address)!==addressKey(delivery)))
      throw new Error("Для автоматического прихода нужен совпадающий адрес заведения и грузополучателя.");
    if(Number(S.venue.points)>1&&(!address||!delivery))throw new Error("Для нескольких заведений укажите адрес этого бара в профиле и проверьте адрес накладной в сопоставлении.");
    if(address&&delivery&&addressKey(address)!==addressKey(delivery))throw new Error("Адрес накладной отличается от адреса этого бара. Сверьте адрес и исправьте распознанную строку в сопоставлении; на другой бар приход не проводится.");
    const date=invoice.date;
    if(date>todayISO())throw new Error("Накладную с будущей датой пока нельзя поставить на приход.");
    const from=S.sec.stock.docs.rest?.res?.snapshot?.date;
    if(automatic&&!from&&!Object.values(S.data.stock).some(r=>r.countDate))
      throw new Error("Для автоматического прихода загрузите датированные остатки или сохраните фактическую инвентаризацию.");
    if(Object.keys(S.data.stock).length&&!from&&!S.data.counts.some(c=>c.date))
      throw new Error("Загрузите датированный остаток бара перед приходом. Так можно исключить двойной учёт.");
    if(from&&date<=from)throw new Error("Дата накладной совпадает с датой учётных остатков или раньше неё. Проверьте приход в учёте.");
    const stock=effectiveStock(), index=stockIndex(stock);
    const newNames=new Set();
    const rows=invoice.rows.map((row,sourceLine)=>{
      const qty=readNumber(row.qty);
      const unit=receiveUnit(row.unit);
      const match=suggestedStockMatch(invoice,row);
      const key=receiveKey(match?.name||row.pos);
      const existing=index.get(key);
      if(!key||!unit||!Number.isFinite(qty)||qty<=0)throw new Error(`«${row.pos}»: проверьте количество и единицу.`);
      if(index.has(key)&&!existing)throw new Error(`«${row.pos}»: название неоднозначно. Сверьте позицию на складе.`);
      if(automatic&&!existing)throw new Error(`«${row.pos}»: сопоставьте с существующей складской позицией.`);
      const targetUnit=existing?.unit||match?.unit||invoiceStockUnit(row)||unit;
      if(match&&existing&&receiveUnit(match.unit)!==existing.unit)throw new Error(`«${row.pos}»: единица складской позиции изменилась. Сопоставьте заново.`);
      const converted=invoiceQuantityIn(row,targetUnit);
      if(converted===null||!Number.isFinite(converted)||converted<=0){
        const hint=targetUnit==="л"?" Проверьте объём по оригиналу. При проверке скана его можно указать отдельно.":" Сверьте фасовку.";
        throw new Error(`Строка ${sourceLine+1}: не удалось пересчитать количество в ${targetUnit}.${hint}`);
      }
      if(existing&&S.data.stock[existing.name]?.countDate>=date)
        throw new Error(`«${row.pos}»: приход может быть уже включён в пересчёт.`);
      if(automatic&&!from&&!S.data.stock[existing.name]?.countDate)
        throw new Error(`«${row.pos}»: нет подтверждённого начального остатка на дату.`);
      const name=existing?.name||match?.name||row.pos;
      if(!existing)newNames.add(name);
      index.set(key,{name,unit:targetUnit});
      return {pos:name,unit:targetUnit,qty:converted,sourceLine,...(Number.isFinite(readNumber(row.sum))?{sum:readNumber(row.sum)}:{})};
    });
    if(!rows.length)throw new Error("В накладной нет товарных строк.");
    const warehouse=S.sec.stock.docs.rest?.res?.snapshot?.warehouse||S.venue.stockName.trim()||"Бар";
    const changes=rows.filter((r,i)=>r.pos!==invoice.rows[i].pos||r.unit!==receiveUnit(invoice.rows[i].unit)||r.qty!==invoice.rows[i].qty);
    return {rows,warehouse,delivery,changes,newNames};
}
function recordReceipt(invoice,prepared,automatic=false){
    const {rows,warehouse}=prepared,receiptAt=new Date().toISOString();
    S.data.receipts=S.data.receipts.concat({invoiceId:invoice.id,date:invoice.date,warehouse,receiptAt,rows,...(automatic?{automatic:true}:{})});
    S.data.invoices=S.data.invoices.map(item=>item.id===invoice.id?{...item,receiptAt,autoReceiptIssue:"",...(automatic?{automaticReceipt:true}:{}),rows:item.rows.map((source,i)=>{
      const r=rows[i];return source.stockMatch||r.pos!==source.pos||r.unit!==receiveUnit(source.unit)||r.qty!==source.qty?
        {...source,stockMatch:{name:r.pos,unit:r.unit}}:source;
    })}:item);
}
function postReceipt(id){
  const invoice=S.data.invoices.find(item=>String(item.id)===id);
  if(!invoice||isDemo())return;
  try{
    const prepared=prepareReceipt(invoice),{rows,warehouse,delivery,changes,newNames}=prepared;
    const preview=changes.slice(0,6).map(r=>`${r.pos}: ${fmt(r.qty,4)} ${r.unit}`).join("\n");
    if(!confirm(`Поставить ${rows.length} строк накладной № ${invoice.number} на склад «${warehouse}» (${venueName()})?${delivery?"\nАдрес поставки: "+delivery:"\nАдрес поставки не указан."}${preview?"\nПосле пересчёта:\n"+preview+(changes.length>6?"\n… и другие позиции":""):""}${newNames.size?"\nНовых позиций: "+newNames.size+". Проверьте, не нужно ли сопоставить их с существующими.":""}\nПодтвердите, что все строки относятся к бару.`))return;
    commitReceiving(()=>{
      recordReceipt(invoice,prepared);
      refreshReceivingFindings(invoiceChecks());
    });
    render(true);toast("Приход отражён на складе DashBar");
  }catch(e){toast(e.message);}
}
function stockReceiptsBlock(){
  if(!S.data.receipts.length)return "";
  const baseDate=S.sec.stock.docs.rest?.res?.snapshot?.date;
  const recent=S.data.receipts.slice(-10).reverse();
  return `<div class="sec"><h2>Приходы в DashBar</h2><p class="muted">Проведено: ${S.data.receipts.length}. ${baseDate?"На остаток влияют приходные движения позже "+ruDate(baseDate)+". ":""}Изменения отражаются в локальном складе.</p>
    ${table(["Дата","Склад","Строк"],recent.map(entry=>[ruDate(entry.date),entry.warehouse,String(entry.rows.length)]))}
    </div>`;
}
function stockBalancesBlock(entries){
  return `<div class="sec"><details class="card"><summary>Все остатки склада · ${entries.length} позиций</summary>
    ${entries.length?table(["Позиция","Количество","Объём / вес","Цена ед. учёта","Стоимость"],entries.map(([name,item])=>[name,fmt(item.qty,4)+" "+item.unit,
      item.physicalUnit?fmt(item.physicalQty,4)+" "+item.physicalUnit:"—",Number.isFinite(item.receiptValue)&&item.physicalQty>0?exactMoney(item.receiptValue/item.physicalQty)+"/"+item.physicalUnit:"—",Number.isFinite(item.receiptValue)?exactMoney(item.receiptValue):"—"])):`<p class="muted">Остатков пока нет. Загрузите остатки бара или проведите накладную.</p>`}
    ${entries.length?`<p class="muted">Стоимость показана только для остатков, полностью сформированных известными приходами DashBar.</p>`:""}
  </details></div>`;
}
function inventoryTotals(count){
  if(count.unpriced==null)return `сохранённая оценка: недостачи ${money(count.short)}, излишки ${money(count.over)}`;
  return `недостачи ${money(count.short)}, излишки ${money(count.over)}${count.unpriced?` · без оценки: ${count.unpriced} строк`:""}${count.withoutBook?` · без учётного остатка: ${count.withoutBook}`:""}`;
}
function inventoryPrice(row,prices){
  const matrix=prices.get(receiveKey(row.pos));
  return receiveUnit(row.unit)&&receiveUnit(row.unit)===receiveUnit(matrix?.unit)?num(matrix.price):0;
}
function possibleResort(count){
  return !count.withoutBook&&count.unpriced===0&&count.short>0&&count.over>0&&Math.abs(count.short-count.over)/Math.max(count.short,count.over)<0.15;
}
function countSources(count){
  if(!count.warehouse||!count.rows.some(row=>row.sources))return "";
  const source=entry=>entry?.file&&entry?.sheet&&entry.line?`${esc(entry.file)} · ${esc(entry.sheet)}, строка ${entry.line}`:"—";
  return `<details><summary>Позиции и источники</summary>
    <p class="muted">${esc(count.warehouse)}${count.formDate?` · бланк от ${ruDate(count.formDate)}`:""}</p>
    <div class="list">${count.rows.filter(r=>r.sources).map(r=>`<div class="li"><div><b>${esc(r.pos)}</b>
      <p class="muted">Факт ${fmt(r.fact,4)} · учёт ${fmt(r.book,4)} · разница ${fmt(r.diff,4)} ${esc(r.unit)}</p>
      <p class="muted">Факт · ${source(r.sources.fact)}${r.sources.factEdited?" · изменён в черновике":""}<br>Учёт · ${source(r.sources.book)}</p>
      </div></div>`).join("")}</div></details>`;
}
function vStock(){
  if(isDemo()) return `<div class="sec"><div class="between"><div class="row"><h2>Три инвентаризации</h2>${q("shortage")}</div>${q("resort")}</div>
   ${table(["Дата","Недостачи, тыс. ₽","Излишки, тыс. ₽"],DEMO.inv)}<p class="muted">Суммы почти равны во всех трёх: это пересортица, а не потери.</p></div>
  <div class="sec"><div class="row"><h2>Заканчивается</h2>${q("stockdays")}</div><div class="list">${DEMO.low.map(r=>`<div class="li"><div><b>${r[0]}</b><span class="muted">остаток ${r[1]}</span></div><span class="val">${r[2]}</span></div>`).join("")}</div></div>
  ${orderBlock()}
  <div class="sec"><div class="row"><h2>Инвентаризация</h2>${q("inventory")}</div><div class="card"><p class="muted">В примере ввод только демонстрационный. В своём баре он работает полностью.</p><button class="btn" data-a="count">Посмотреть ввод</button></div></div>${secFindings("stock")}`;
  const balances=stockEntries();
  const workStarted=balances.length||S.data.counts.length||S.draft;
  const documents=setup("stock");
  return `${stockBalancesBlock(balances)}
  ${workStarted?"":documents}
  <div class="sec" id="stock-count"><div class="between"><div class="row"><h2>Инвентаризация</h2>${q("inventory")}</div><button class="btn s p" data-a="count">${S.draft?"Продолжить ввод":"Начать ввод"}</button></div>
   ${S.data.counts.length?`<div class="list">${S.data.counts.slice(0,5).map(c=>`<div class="li"><div><b>${ruDate(c.date)}</b><span class="muted">${c.rows.length} позиций · ${inventoryTotals(c)}</span>${countSources(c)}</div><span class="val n">${possibleResort(c)?"возможна пересортица":"—"}</span></div>`).join("")}</div>`:`<div class="card"><p class="muted">Инвентаризаций пока нет. Загрузите ведомость или начните ввод вручную.</p></div>`}</div>
  <div class="sec"><div class="row"><h2>Заканчивается</h2>${q("stockdays")}</div>${lowStockBlock()}</div>
  ${orderBlock()}
  ${stockReceiptsBlock()}
  ${secFindings("stock")}
  ${workStarted?documents:""}`;
}
function barSalesPeriod(){
  const sales=S.sec.reports.docs.sales, period=sales?.res?.usagePeriod;
  if(!S.data.sales.some(row=>row.src===BAR_SALES_SOURCE))return {note:"Загрузите продажи бара в разделе «Отчёты»."};
  if(!period)return {note:"Для расчёта нужен период продаж. Укажите над таблицей «с ДД.ММ.ГГГГ по ДД.ММ.ГГГГ»."};
  const {start,end}=period;
  if(!start||!end||parseDate(start)!==start||parseDate(end)!==end||end<start)
    return {note:"Проверьте даты периода продаж."};
  const duration=(Date.parse(end)-Date.parse(start))/86400000+1;
  return {start,end,duration,note:`Продажи с ${ruDate(start)} по ${ruDate(end)} · ${sales.name||"отчёт"}.`};
}
function stockUsage(stock=effectiveStock()){
  const sales=barSalesPeriod();
  if(!sales.duration)return sales;
  const snapshot=S.sec.stock.docs.rest?.res?.snapshot?.date;
  if(!snapshot)return {note:"Для расчёта загрузите датированный снимок остатков."};
  if(snapshot<sales.end)return {note:"Снимок остатков старше отчёта о продажах. Загрузите более свежие остатки."};
  const consumption=salesConsumption(stock);
  const note=consumption.recipeSales?
    consumption.skipped.size?" Заказ по ТТК доступен после проверки несопоставленных продаж в отчёте «Факт и норма».":
    " Нормативный расход рассчитан по загруженным рабочим ТТК. Проверьте, что они действовали в период продаж.":"";
  return {...sales,consumption,note:`Остатки на ${ruDate(snapshot)}. ${sales.note}${note}`};
}
function dailyUse(pos,unit,usage=stockUsage()){
  const data=usage.consumption, key=receiveKey(pos);
  if(!data||!receiveUnit(unit)||(data.recipeSales&&data.skipped.size)||data.skipped.has(key))return null;
  const total=data.totals.get(key);
  const stockUnit=data.positions.get(key)?.unit;
  const qty=convertQuantity(total,stockUnit,unit);
  return qty!==null&&qty>=0?qty/usage.duration:null;
}
function lowStockBlock(){
  const stock=effectiveStock(), usage=stockUsage(stock), rows=[];
  for(const [p,item] of Object.entries(stock)){
    const q=num(item.qty), u=dailyUse(p,item.unit,usage);
    if(q<=0)rows.push([p,fmt(q),"нулевой остаток"]);
    else if(u>0&&q/u<=S.set.lowDays)rows.push([p,fmt(q),fmt(q/u,1)+" дн."]);
  }
  const note=`<p class="muted">${esc(usage.note)}</p>`;
  if(!rows.length)return `<div class="card">${note}${usage.duration&&!(usage.consumption.recipeSales&&usage.consumption.skipped.size)?
    '<p class="muted">Среди позиций с сопоставимыми продажами запас ниже порога не найден.</p>':""}</div>`;
  return note+`<div class="list">${rows.slice(0,10).map(r=>`<div class="li"><div><b>${esc(r[0])}</b><span class="muted">остаток ${esc(r[1])}</span></div><span class="val">${esc(r[2])}</span></div>`).join("")}</div>`;
}
function orderBlock(){
  const rows=S.order;
  return `<div class="sec" id="stock-order"><div class="between"><div class="row"><h2>Заказ</h2>${q("order")}</div><button class="btn s" data-a="ordsuggest">Собрать из остатков</button></div>
   <div class="list">${rows.length?rows.map((r,i)=>`<div class="li"><div><b>${esc(r.pos)}</b>${r.unit?`<span class="muted">${esc(r.unit)}</span>`:""}</div><div class="row"><input class="in qty" data-ord="${i}" value="${esc(r.qty)}" inputmode="decimal" aria-label="Количество"><button class="q" data-a="orddel" data-i="${i}" aria-label="Убрать">×</button></div></div>`).join(""):`<div class="li"><div><span class="muted">Заказ пуст. Соберите из остатков или добавьте позицию.</span></div></div>`}</div>
   <div class="row"><input class="in" id="ord-new" placeholder="Позиция, например «Лайм, кг»" aria-label="Новая позиция"><button class="btn" data-a="ordadd">Добавить</button></div>
   ${rows.length?`<details class="card disclosure order-export"><summary>Экспорт заказа</summary>
    <div class="btns"><button class="btn s" data-a="ordcopy">Скопировать текст</button><button class="btn s" data-a="orddown">Скачать TXT</button>
    ${typeof navigator!=="undefined"&&typeof navigator.share==="function"?'<button class="btn s" data-a="ordshare">Поделиться</button>':""}</div></details>`:""}</div>`;
}
function orderText(){
  if(S.order.some(r=>!Number.isFinite(readNumber(r.qty))||readNumber(r.qty)<=0)){
    toast("Укажите количество больше нуля для каждой позиции заказа");
    return "";
  }
  return "Заказ, "+venueName()+":\n"+S.order.map(r=>"• "+r.pos+": "+fmt(readNumber(r.qty),4)+(r.unit?" "+r.unit:"")).join("\n");
}
function suggestOrder(stock=effectiveStock(),usage=stockUsage(stock)){
  const out=[];
  for(const [p,item] of Object.entries(stock)){
    const q=num(item.qty), unit=item.unit||"", u=dailyUse(p,unit,usage);
    if(u>0){const d=q/u; if(d<=S.set.lowDays) out.push({pos:p,qty:Math.max(1,Math.ceil(u*7-q)),unit});}
  }
  return out;
}
