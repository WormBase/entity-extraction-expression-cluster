import argparse
import datetime
import logging
import os
import re
from typing import Dict, List

from wbtools.literature.corpus import CorpusManager
from wbtools.literature.paper import ABCRequestError, WBPaper

logger = logging.getLogger(__name__)

SEARCH_SENTENCES = ['Gene Expression Omnibus', 'ArrayExpress', 'differentially expressed', 'differential expression']

RESULTS_FILE_PATTERN = re.compile(r"^\d{8}_\d{8}_results\.csv$")
# papers whose Markdown files the ABC has not converted yet: retried at every run, then given up after
# MAX_PENDING_DAYS
PENDING_FILE_NAME = "pending_markdown.tsv"
MAX_PENDING_DAYS = 60
DATE_FORMAT = "%Y%m%d"


def read_pending(pending_path: str) -> Dict[str, str]:
    """read the papers waiting for their ABC Markdown files

    Returns:
        Dict[str, str]: the date (YYYYMMDD) on which each paper was first found without Markdown, by paper id
    """
    pending = {}
    if os.path.isfile(pending_path):
        with open(pending_path) as pending_file:
            for line in pending_file:
                fields = line.strip().split("\t")
                if len(fields) == 2:
                    pending[fields[0]] = fields[1]
    return pending


def write_pending(pending_path: str, pending: Dict[str, str]) -> None:
    if not pending:
        if os.path.isfile(pending_path):
            os.remove(pending_path)
        return
    with open(pending_path, 'w') as pending_file:
        for paper_id, first_seen in sorted(pending.items()):
            pending_file.write(paper_id + "\t" + first_seen + "\n")


def load_papers(cm: CorpusManager, args, from_date: str, exclude_ids: List[str], pending_ids: List[str]) -> None:
    """select the papers to process from the WB database, without their text

    The text is read afterwards from the ABC Markdown files, one paper at a time, so that a paper not converted yet
    does not stop the run.
    """
    common_args = dict(db_name=args.db_name, db_user=args.db_user, db_password=args.db_password,
                       db_host=args.db_host, pap_types=["Journal_article"], load_pdf_files=False,
                       load_bib_info=False, load_curation_info=False)
    cm.load_from_wb_database(from_date=from_date, exclude_ids=exclude_ids, **common_args)
    if pending_ids:
        cm.load_from_wb_database(paper_ids=pending_ids, **common_args)


def load_markdown_text(paper: WBPaper) -> bool:
    try:
        return paper.load_text_from_abc_markdown()
    except ABCRequestError as e:
        logger.info(f"No usable ABC Markdown text for paper {paper.paper_id} yet: {e}")
        return False


def main():
    parser = argparse.ArgumentParser(description="String matching pipeline for expression clusters")
    parser.add_argument("-N", "--db-name", metavar="db_name", dest="db_name", type=str)
    parser.add_argument("-U", "--db-user", metavar="db_user", dest="db_user", type=str)
    parser.add_argument("-P", "--db-password", metavar="db_password", dest="db_password", type=str, default="")
    parser.add_argument("-H", "--db-host", metavar="db_host", dest="db_host", type=str)
    parser.add_argument("-l", "--log-file", metavar="log_file", dest="log_file", type=str, default=None,
                        help="path to log file")
    parser.add_argument("-L", "--log-level", dest="log_level", choices=['DEBUG', 'INFO', 'WARNING', 'ERROR',
                                                                        'CRITICAL'], default="INFO",
                        help="set the logging level")
    parser.add_argument("-f", "--from-date", metavar="from_date", dest="from_date", type=str,
                        help="use only articles included in WB on or after the specified date")
    parser.add_argument("-d", "--working-dir", metavar="working_dir", dest="working_dir", type=str)

    args = parser.parse_args()
    logging.basicConfig(filename=args.log_file, level=args.log_level,
                        format='%(asctime)s - %(name)s - %(levelname)s:%(message)s')

    today = datetime.datetime.now()
    cm = CorpusManager()
    os.makedirs(args.working_dir, exist_ok=True)
    results_files = sorted([f for f in os.listdir(args.working_dir) if RESULTS_FILE_PATTERN.match(f) and
                            os.path.isfile(os.path.join(args.working_dir, f))])
    latest_file = results_files[-1] if results_files else None
    from_date = latest_file.split("_")[0] if latest_file else args.from_date
    exclude_ids = [line.split("\t")[0].replace("WBPaper", "") for line in open(
        os.path.join(args.working_dir, latest_file))] if latest_file else []
    pending_path = os.path.join(args.working_dir, PENDING_FILE_NAME)
    pending = read_pending(pending_path)
    load_papers(cm, args, from_date, exclude_ids, list(pending.keys()))
    logger.info(f"Finished loading papers from DB: {cm.size()} papers, {len(pending)} of them retried from "
                f"{PENDING_FILE_NAME}")
    match_regex_arr = [re.compile(r"(?i)[\s\(\[\{\.,;:\'\"\<](" + search_sent + r")[\s\.;:,'\"\)\]\}\>\?]") for
                       search_sent in SEARCH_SENTENCES]
    pap_sent_matches = {}
    for paper in cm.get_all_papers():
        if not load_markdown_text(paper):
            first_seen = pending.get(paper.paper_id, today.strftime(DATE_FORMAT))
            if (today - datetime.datetime.strptime(first_seen, DATE_FORMAT)).days > MAX_PENDING_DAYS:
                logger.warning(f"Giving up on paper {paper.paper_id}: no ABC Markdown text since {first_seen}")
                pending.pop(paper.paper_id, None)
            else:
                pending[paper.paper_id] = first_seen
            continue
        pending.pop(paper.paper_id, None)
        logger.info("Extracting Expression Cluster info from paper " + paper.paper_id)
        fulltext = paper.get_text_docs(include_supplemental=True, return_concatenated=True)
        fulltext = fulltext.replace('\n', ' ')
        pap_sent_matches[paper.paper_id] = [(search_sent, len(re.findall(match_regex, fulltext))) for
                                            match_regex, search_sent in zip(match_regex_arr, SEARCH_SENTENCES)]
    write_pending(pending_path, pending)
    logger.info(f"Processed {len(pap_sent_matches)} papers; {len(pending)} papers waiting for ABC Markdown text")
    file_name = today.strftime(DATE_FORMAT) + "_" + from_date + "_results.csv"
    if sum([num_match for sent_match in pap_sent_matches.values() for _, num_match in sent_match]) > 0:
        logger.info("Found one or more papers matching search criteria")
        with open(os.path.join(args.working_dir, file_name), 'w') as out_file:
            for pap_id, sent_matches in pap_sent_matches.items():
                if sum([num_match for _, num_match in sent_matches]) > 0:
                    out_file.write("WBPaper" + str(pap_id) + "\t" +
                                   str(sum([num_match for _, num_match in sent_matches])) + "\t" +
                                   " ".join([sent + "(" + str(num_match) + ")" for sent, num_match in
                                             sent_matches]) + "\n")
    else:
        logger.info("No papers matched")
    logger.info("Finished")


if __name__ == '__main__':
    main()
