from app.services.hedging_pair_service import hedging_pair_service
for x in ['XAU','ICXAU','BY03']:
 p=hedging_pair_service.get_pair(x); print(x,p, getattr(p,'symbol_a',None),getattr(p,'symbol_b',None),getattr(getattr(p,'symbol_b',None),'platform_id',None))