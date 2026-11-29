"""Record the next verified Proxy workflow checkpoint; no DCC operations."""
import argparse
import sys
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from cgi_pipeline.capabilities.maya.asset.proxy_rig.delivery_gate import STAGES,check_steps,read,record_step


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--steps',required=True)
    parser.add_argument('--stage',choices=STAGES)
    parser.add_argument('--evidence',action='append',default=[])
    parser.add_argument('--reuse-reason',default='')
    parser.add_argument('--check',action='store_true')
    args=parser.parse_args()
    if args.check:
        problems=check_steps(read(args.steps))
        if problems:parser.exit(1,'\n'.join(problems)+'\n')
        print('All eight checkpoints verified.')
    else:
        if not args.stage:parser.error('--stage is required when recording')
        state=record_step(args.steps,args.stage,args.evidence,reuse_reason=args.reuse_reason)
        print(str(len(state['stages']))+'/8 '+args.stage+' verified')


if __name__=='__main__':main()
