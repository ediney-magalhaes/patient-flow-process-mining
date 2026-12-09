# =============================================================================
# gold_transformation.py
# Pipeline Gold — Event Log Canônico para Process Mining
#
# Consome as tabelas Silver e produz:
#   - gold_events_*        : eventos normalizados por fonte
#   - gold_event_log       : event log unificado (UNION ALL)
#   - gold_case_attributes : atributos do caso para enriquecimento analítico
#
# Pipeline: gold_transformations
# Schema:   hospital_santa_rosa.gold_fluxo
#
# ATUALIZAÇÃO (18/08/2026): adicionada a coluna `data_referencia` em todas as
# 7 fontes gold_events_* — data pura (sem hora) representando quando o evento
# aconteceu de fato, na origem correta por fonte (mesma lógica do RQ-009:
# DT_ATENDIMENTO em vez de ts_chegada). Motivação: cálculos de `ano_mes` feitos
# em cima de `timestamp` (que tem hora) sofrem de dois problemas — (1) eventos
# próximos da virada de meia-noite podem cair no mês/dia errado por segundos de
# diferença; (2) em cirurgias, o primeiro evento do trace costuma ser "Aviso de
# Cirurgia" (agendamento administrativo, pode ocorrer meses antes do
# procedimento real), distorcendo qualquer análise que assuma "primeiro evento
# = quando o caso aconteceu". `data_referencia` resolve os dois problemas na
# origem, uma vez, em vez de cada notebook consumidor reimplementar sua própria
# lógica de correção.
#
# ATUALIZAÇÃO (22/09/2026, resolve ADR-0018): `ano_mes` em todas as 7 fontes
# gold_events_* deixa de ser recalculado por `F.date_format(timestamp, ...)`
# (mês do timestamp de cada evento individual) e passa a propagar direto a
# coluna `ano_mes` já existente na Silver — originada do nome do arquivo na
# anonimização (ver ADR-0018), representando o mês do LOTE de ingestão, não
# o mês de cada evento pontual. O cálculo por timestamp permitia que um
# único caso de um mês "vazasse" fragmentos para gold_event_log em meses
# vizinhos (ex: "Aviso de Cirurgia" registrado semanas antes do procedimento),
# contaminando qualquer filtro de ano_mes que dependesse de contagem de
# meses distintos na tabela (caso real: notebook de Process Mining lendo
# esses fragmentos como se fossem histórico real). A propagação da coluna
# de lote elimina essa contaminação na origem.
# =============================================================================

import dlt
from pyspark.sql import functions as F
from pyspark.sql.window import Window

#------------------------------------------------------------------------------
# gold_events_movimentacoes
# Normaliza eventos de movimentação de leito para o schema canônico
#-----------------------------------------------------------------------------

@dlt.table(
    name="gold_events_movimentacoes",
    comment="Eventos de movimentação de leito no schema canônico do event log"
)
def gold_events_movimentacoes():

    # leitura da tabela silver movimentacoes — já traz ano_mes de lote (ADR-0018)
    df_silver = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_movimentacoes")

    # unidades renomeadas ao longo do tempo: GINECOLOGIA/OBSTETRICIA era o nome
    # antigo (antes de 2025) da unidade TERREO — unifica no nome atual
    def normaliza_unidade(coluna):
        unidade = F.trim(coluna)
        return F.when(unidade == "GINECOLOGIA/OBSTETRICIA", F.lit("TERREO")).otherwise(unidade)

    # mapa leito → unidade, calculado POR MÊS DE LOTE (um leito pode mudar de
    # unidade entre anos). Em TRANSFER. DE a UNIDADE é a do destino (entrada);
    # em TRANSFER. PARA é a da origem (saída). Lê a Silver antes da deduplicação,
    # para usar as duas linhas do mesmo evento físico
    mapa_unidade = (
        df_silver.filter(F.col("TIPO") == "TRANSFER. DE")
            .select("ano_mes", F.trim(F.col("DESTINO")).alias("leito"),
                    normaliza_unidade(F.col("UNIDADE")).alias("unidade"))
        .unionByName(
            df_silver.filter(F.col("TIPO") == "TRANSFER. PARA")
                .select("ano_mes", F.trim(F.col("ORIGEM")).alias("leito"),
                        normaliza_unidade(F.col("UNIDADE")).alias("unidade"))
        )
        .filter(F.col("leito").isNotNull() & (F.col("leito") != ""))
        .groupBy("ano_mes", "leito")
        .agg(F.max("unidade").alias("unidade"))
    )
    mapa_origem = mapa_unidade.select(
        F.col("ano_mes").alias("ano_mes_o"), F.col("leito").alias("leito_o"), F.col("unidade").alias("unidade_o"))
    mapa_destino = mapa_unidade.select(
        F.col("ano_mes").alias("ano_mes_d"), F.col("leito").alias("leito_d"), F.col("unidade").alias("unidade_d"))

    # deduplica eventos de transferência — TRANSFER. DE e TRANSFER. PARA
    # descrevem o mesmo evento físico (mesmo timestamp, mesma origem/destino),
    # registrados duas vezes na origem; mantém só uma ocorrência por evento
    df = df_silver.dropDuplicates(["CD_INTERNACAO", "DT_HR_MOVIMENTACAO", "ORIGEM", "DESTINO"])

    # origem e destino em texto, "Externo" quando vazios
    df = df.withColumn("origem_txt", F.coalesce(F.nullif(F.trim(F.col("ORIGEM")), F.lit("")), F.lit("Externo")))
    df = df.withColumn("destino_txt", F.coalesce(F.nullif(F.trim(F.col("DESTINO")), F.lit("")), F.lit("Externo")))

    # traduz leito para unidade, no mês do próprio evento; sem unidade no mapa,
    # mantém o leito (ou "Externo") no nome
    df = df.join(mapa_origem,
                 (df["ano_mes"] == mapa_origem["ano_mes_o"]) & (df["origem_txt"] == mapa_origem["leito_o"]),
                 "left")
    df = df.join(mapa_destino,
                 (df["ano_mes"] == mapa_destino["ano_mes_d"]) & (df["destino_txt"] == mapa_destino["leito_d"]),
                 "left")
    df = df.withColumn("unidade_origem", F.coalesce(F.col("unidade_o"), F.col("origem_txt")))
    df = df.withColumn("unidade_destino", F.coalesce(F.col("unidade_d"), F.col("destino_txt")))

    # renomeia colunas existentes para o schema canônico
    df = df.withColumnRenamed("CD_INTERNACAO", "case_id")

    # activity: nome original, com o leito (inalterado)
    df = df.withColumn(
        "activity",
        F.when(F.col("TIPO").isin("TRANSFER. DE", "TRANSFER. PARA"),
            F.concat(F.lit("TRANSFERÊNCIA: "), F.col("origem_txt"), F.lit(" → "), F.col("destino_txt"))
        ).otherwise(
            F.concat(F.col("TIPO"), F.lit(": "), F.col("origem_txt"), F.lit(" → "), F.col("destino_txt"))
        )
    )

    # activity_unidade: mesmo nome, com a unidade no lugar do leito (usada nas variantes)
    df = df.withColumn(
        "activity_unidade",
        F.when(F.col("TIPO").isin("TRANSFER. DE", "TRANSFER. PARA"),
            F.concat(F.lit("TRANSFERÊNCIA: "), F.col("unidade_origem"), F.lit(" → "), F.col("unidade_destino"))
        ).otherwise(
            F.concat(F.col("TIPO"), F.lit(": "), F.col("unidade_origem"), F.lit(" → "), F.col("unidade_destino"))
        )
    )

    df = df.withColumnRenamed("DT_HR_MOVIMENTACAO", "timestamp")
    df = df.withColumn("location", normaliza_unidade(F.col("UNIDADE")))

    # adiciona colunas fixas do schema canônico
    df = df.withColumn("lifecycle", F.lit("complete"))
    df = df.withColumn("event_type", F.lit("movimentacao"))
    df = df.withColumn("case_type", F.lit("internacao"))
    df = df.withColumn("outcome", F.lit(None).cast("string"))
    df = df.withColumn("resource", F.lit(None).cast("string"))
    df = df.withColumn("especialidade", F.lit(None).cast("string"))
    df = df.withColumn("source", F.lit("silver_movimentacoes"))
    # ano_mes NÃO é recalculado aqui — a coluna de lote já veio da Silver (ADR-0018)

    # data pura de referência — DT_HR_MOVIMENTACAO é o único timestamp
    # disponível nesta fonte, truncada para eliminar risco de virada de dia/mês
    df = df.withColumn("data_referencia", F.to_date(F.col("timestamp")))
    df = df.withColumn("case_id_jornada", F.col("case_id"))

    # seleciona as colunas do schema canônico, mais activity_unidade
    return df.select(
        "case_id", "activity", "timestamp", "lifecycle",
        "event_type", "case_type", "outcome", "resource",
        "especialidade", "location", "source", "ano_mes",
        "data_referencia", "case_id_jornada", "activity_unidade"
    )

@dlt.table(
    name="gold_events_internacoes",
    comment="Eventos de internação no schema canônico do event log"
)
def gold_events_internacoes():

    # leitura da tabela silver internacoes — já traz ano_mes de lote (ADR-0018)
    df = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_internacoes")

    df = df.withColumnRenamed("UNIDADE", "location")

    # adiciona colunas fixas do schema canônico
    df = df.withColumn("lifecycle", F.lit("complete"))
    df = df.withColumn("event_type", F.lit("internacao"))
    df = df.withColumn("case_type", F.lit("internacao"))
    df = df.withColumn("outcome", F.lit(None).cast("string"))
    df = df.withColumn("resource", F.col("PRESTADOR"))
    df = df.withColumn("especialidade", F.col("ESPECIALID_ATEND"))
    df = df.withColumn("source", F.lit("silver_internacoes"))

    # data pura de referência — DT_HR_ATENDIMENTO é timestamp (data + hora
    # combinadas), truncada para representar a entrada real da internação,
    # mesmo princípio do RQ-009 (DT_ATENDIMENTO como referência confiável)
    df = df.withColumn("data_referencia", F.to_date(F.col("DT_HR_ATENDIMENTO")))

    # cria a tabela com data e hora da internação
    df_internacao = df.withColumn("activity", F.lit("Internacao")) \
                      .withColumnRenamed("DT_HR_ATENDIMENTO", "timestamp") \
                      .withColumnRenamed("CD_INTERNACAO", "case_id") \
                      .withColumn("case_id_jornada", F.col("case_id")) \
                      .select(
                          "case_id", "activity", "timestamp", "lifecycle",
                            "event_type", "case_type", "outcome", "resource",
                            "especialidade", "location", "source", "ano_mes",
                            "data_referencia", "case_id_jornada"
                        )
    
    # cria a tabela com data e hora da alta
    df_alta = df.withColumn("activity", F.lit("Alta da Internacao")) \
                .withColumnRenamed("DT_HR_ALTA", "timestamp") \
                .withColumnRenamed("CD_INTERNACAO", "case_id") \
                .withColumn("case_id_jornada", F.col("case_id")) \
                .select(
                    "case_id", "activity", "timestamp", "lifecycle",
                    "event_type", "case_type", "outcome", "resource",
                    "especialidade", "location", "source", "ano_mes",
                    "data_referencia", "case_id_jornada"
                    )
    # captura o resultado do union antes de retornar
    df_resultado = df_internacao.unionByName(df_alta)
    # ano_mes já vem íntegro dos dois sub-DataFrames — não recalculado

    return df_resultado


@dlt.table(
    name="gold_events_altas",
    comment="Eventos de altas no schema canônico do event log"
)
def gold_events_altas():

    # leitura da tabela silver_altas — já traz ano_mes de lote (ADR-0018)
    df = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_altas")

    # renomeia a coluna de unidade
    df = df.withColumnRenamed("UNID_INT", "location")

    # adiciona colunas fixas do schema canônico
    df = df.withColumn("lifecycle", F.lit("complete"))
    df = df.withColumn("event_type", F.lit("alta"))
    df = df.withColumn("case_type", F.lit("alta"))
    df = df.withColumn("outcome", F.lit(None).cast("string"))
    df = df.withColumn("resource", F.lit(None).cast("string"))
    df = df.withColumn("especialidade", F.col("DS_ESPECIALID"))
    df = df.withColumn("source", F.lit("silver_altas"))

    # data pura de referência — DT_HR_ALTA_FINAL é o fechamento real do caso
    # de alta (data + hora combinadas na origem, apesar do nome sem "HR"
    # sugerir o contrário — confirmado via planilha fonte: DT_ALTA_FINAL e
    # HR_ALTA_FINAL vêm separadas na extração e são fundidas no Silver)
    df = df.withColumn("data_referencia", F.to_date(F.col("DT_HR_ALTA_FINAL")))
    df = df.withColumn("case_id_jornada", F.col("ATENDIMENTO"))

    # cria o DataFrame de prescrição da alta
    df_prescricao_alta = df.withColumn("activity", F.lit("Prescricao de alta")) \
                           .withColumnRenamed("DT_HR_PRE_MED", "timestamp") \
                           .withColumnRenamed("ATENDIMENTO", "case_id") \
                           .withColumn("resource", F.col("PREST_ALTA")) \
                           .select(
                               "case_id", "activity", "timestamp", "lifecycle",
                               "event_type", "case_type", "outcome", "resource",
                               "especialidade", "location", "source", "ano_mes",
                               "data_referencia", "case_id_jornada"
                           )
    
    # cria o DataFrame de alta médica
    df_alta_medica = df.withColumn("activity", F.lit("Alta médica")) \
                       .withColumnRenamed("DT_HR_ALTA_MEDICA", "timestamp") \
                       .withColumnRenamed("ATENDIMENTO", "case_id") \
                       .select(
                           "case_id", "activity", "timestamp", "lifecycle",
                            "event_type", "case_type", "outcome", "resource",
                            "especialidade", "location", "source", "ano_mes",
                            "data_referencia", "case_id_jornada"
                       )
    
    # cria o DataFrame de alta hospitalar
    df_alta_hospitalar = df.withColumn("activity", F.lit("Alta Hospitalar")) \
                           .withColumnRenamed("DT_HR_ALTA_FINAL", "timestamp") \
                           .withColumnRenamed("ATENDIMENTO", "case_id") \
                           .select(
                               "case_id", "activity", "timestamp", "lifecycle",
                                "event_type", "case_type", "outcome", "resource",
                                "especialidade", "location", "source", "ano_mes",
                                "data_referencia", "case_id_jornada"
                           )
    
    # seleciona apenas as colunas do schema canônico na ordem correta
    df_result = df_prescricao_alta.unionByName(df_alta_medica).unionByName(df_alta_hospitalar)
    # ano_mes já vem íntegro dos três sub-DataFrames — não recalculado
    return df_result

@dlt.table(
    name="gold_events_cirurgias",
    comment="Eventos de cirurgias no schema canônico do event log"
)
def gold_events_cirurgias():

    # leitura da tabela silver_cirurgias — já traz ano_mes de lote (ADR-0018)
    df = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_cirurgias")

    # mantém só o procedimento principal
    df = df.filter(F.col("SN_PRINCIPAL") == "SIM")

    # renomeia a coluna de sala cirúrgica
    df = df.withColumnRenamed("SALA_CIRURGIA", "location")

    # lista de eventos
    eventos = [
        ("DT_AVISO_CIRURGIA",        "Aviso de Cirurgia",               None),
        ("DT_AGENDA_CIR",            "Agendamento de Cirurgia",         None),
        ("INICIO_PROGRAMADO_CIRURGIA", "Inicio Programado da Cirurgia", None),
        ("FINAL_PROGRAMADO_CIRURGIA",  "Fim Programado da Cirurgia",    None),
        ("DT_HR_ENTRADA_SALA_CIRURG",  "Entrada na Sala Cirurgica",     None),
        ("INICIO_ANESTESIA",           "Inicio da Anestesia",           "ANESTESISTA_01"),
        ("DT_INICIO_CIRURGIA",         "Inicio da Cirurgia",            "CIRURGIAO_01"),
        ("DT_FIM_CIRURGIA",            "Fim da Cirurgia",               "CIRURGIAO_01"),
        ("FIM_ANESTESIA",              "Fim da Anestesia",              "ANESTESISTA_01"),
        ("DT_HR_SAIDA_SALA_CIRURG",    "Saida da Sala Cirurgica",       None),
        ("INICIO_LIMPEZA",             "Inicio da Limpeza da Sala",     None),
        ("FIM_LIMPEZA",                "Fim da Limpeza da Sala",        None),
    ]

    # adiciona colunas fixas do schema canônico
    df = df.withColumn("lifecycle", F.lit("complete"))
    df = df.withColumn("event_type", F.lit("cirurgia"))
    df = df.withColumn("case_type", F.lit("cirurgico"))
    df = df.withColumn("outcome", F.lit(None).cast("string"))
    df = df.withColumn("resource", F.lit(None).cast("string"))
    df = df.withColumn("especialidade", F.col("ESPECIALIDADE"))
    df = df.withColumn("source", F.lit("silver_cirurgias"))

    # data pura de referência — DATA_INICIO_CIRURGIA (não DT_INICIO_CIRURGIA)
    # é a mesma coluna já usada em gold_patient_journey como DT_CIRURGIA —
    # reaproveita decisão já validada, em vez de usar o primeiro evento do
    # trace (Aviso de Cirurgia), que é agendamento administrativo e pode
    # ocorrer meses antes do procedimento real (achado: 112 de 117 casos
    # de ano_mes incorreto em gold_variant_analysis vinham dessa distorção)
    df = df.withColumn("data_referencia", F.to_date(F.col("DATA_INICIO_CIRURGIA")))
    df = df.withColumn("case_id_jornada", F.col("ATENDIMENTO"))

    # itera a lista de eventos para criar os DataFrames
    
    df_resultado = None

    for coluna_timestamp, nome_atividade, coluna_resource in eventos:
        # verifica evento por evento de onde vem resource
        if coluna_resource is None:
            df_evento = df.withColumn("resource", F.lit(None).cast("string"))
        else:
            df_evento = df.withColumn("resource", F.col(coluna_resource))
        
        df_evento = df_evento.withColumn("activity", F.lit(nome_atividade)) \
                      .withColumnRenamed(coluna_timestamp, "timestamp") \
                      .withColumnRenamed("ATENDIMENTO", "case_id") \
                      .select(
                          "case_id", "activity", "timestamp", "lifecycle",
                          "event_type", "case_type", "outcome", "resource",
                          "especialidade", "location", "source", "ano_mes",
                          "data_referencia", "case_id_jornada"
                        ) 
        if df_resultado is None:
            df_resultado = df_evento
        else:
            df_resultado = df_resultado.unionByName(df_evento)
    
    # ano_mes já vem íntegro de cada df_evento — não recalculado
    return df_resultado

@dlt.table(
    name="gold_events_emergencia",
    comment="Eventos da emergência no schema canônico do event log"
)
def gold_events_emergencia():

    # leitura da tabela silver_emergencia — já traz ano_mes de lote (ADR-0018)
    df = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_atendimento_emergencia")

    # cria a coluna location nula, pois a mart do projeto pipeline-analytics não traz a coluna com o local de procedência do paciente
    df = df.withColumn("location", F.lit(None).cast("string"))

    # lista de eventos
    eventos = [
        ("DT_HR_TOTEM_RECEP",          "Chegada ao Pronto-Socorro"),
        ("INICIO_CLASSIFICACAO",       "Início da Triagem"),
        ("DT_HR_CLASSIF_RISCO",        "Classificação de Risco"),
        ("DH_CADASTRO_RECEPCAO",       "Início do Cadastro"),
        ("FIM_CAD_RECEP",              "Fim do Cadastro"),
        ("INI_ATD_MEDICO",             "Início da Consulta Médica"),
        ("FIM_ATD_MEDICO",             "Fim da Consulta Médica"),
        ("DT_HR_ALTA",                 "Alta da Emergência"),
    ]

    # adiciona colunas fixas do schema canônico
    df = df.withColumn("lifecycle", F.lit("complete"))
    df = df.withColumn("event_type", F.lit("emergencia"))
    df = df.withColumn("case_type", F.lit("emergencia"))
    df = df.withColumn("outcome", F.lit(None).cast("string"))
    df = df.withColumn("resource", F.col("PRESTADOR"))
    df = df.withColumn("especialidade", F.col("ESPECIALIDADE"))
    df = df.withColumn("source", F.lit("silver_atendimento_emergencia"))

    # data pura de referência — DT_ATENDIMENTO, mesma coluna já validada e
    # usada no RQ-009 para gold_patient_journey (em vez de ts_chegada, que
    # é timestamp de totem e não confiável como referência)
    df = df.withColumn("data_referencia", F.to_date(F.col("DT_ATENDIMENTO")))

    # coluna da jornada completa do paciente
    df = df.withColumn(
        "case_id_jornada",
        F.coalesce(F.col("atend_internacao"), F.col("CD_ATENDIMENTO"))
    )

    # itera sobre os eventos e constrói os DataFrames
    df_resultado = None
    for coluna_timestamp, nome_atividade in eventos:
        df_evento = df.withColumn("activity", F.lit(nome_atividade)) \
                      .withColumnRenamed(coluna_timestamp, "timestamp") \
                      .withColumnRenamed("CD_ATENDIMENTO", "case_id") \
                      .select(
                          "case_id", "activity", "timestamp", "lifecycle",
                          "event_type", "case_type", "outcome", "resource",
                          "especialidade", "location", "source", "ano_mes",
                          "data_referencia", "case_id_jornada"
                        )
        if df_resultado is None:
            df_resultado = df_evento
        else:
            df_resultado = df_resultado.unionByName(df_evento)
    
    # ano_mes já vem íntegro de cada df_evento — não recalculado
    return df_resultado

@dlt.table(
    name="gold_events_exames_imagem",
    comment="Eventos da radiologia no schema canônico do event log"
)
def gold_events_exames_imagem():

    # leitura da tabela silver_exames_imagem — já traz ano_mes de lote (ADR-0018)
    df = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_exames_imagem")

    # verifica correspondência de exames de imagem na emergência
    df_ponte = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_atendimento_emergencia") \
        .select("CD_ATENDIMENTO", "atend_internacao")

    df = df.join(df_ponte, on="CD_ATENDIMENTO", how="left")

    # lista de eventos
    eventos = [
        ("DATA_HORA_PRESCRICAO",       "Prescrição do Exame de Imagem",  "MEDICO_SOLICITANTE"),
        ("STATUS_ADMITIDO",            "Admissão no RIS",                None),
        ("STATUS_LIBERADO",            "Liberação para Início do Exame", None),
        ("STATUS_INICIO_PREPARO",      "Início do Preparo",              None),
        ("STATUS_FIM_PREPARO",         "Fim do Preparo",                 None),
        ("STATUS_INICIO_EXAME",        "Início do Exame",                None),
        ("STATUS_TERMINO_EXAME",       "Término do Exame de Imagem",     None),
        ("DATA_DITADO",                "Ditado do Laudo",                None),
        ("DATA_LAUDO",                 "Laudo Registrado no Sistema",    None),
        ("STATUS_APROVADO",            "Laudo Aprovado",                 None),
    ]

    # adiciona colunas fixas do schema canônico
    df = df.withColumn("lifecycle", F.lit("complete"))
    df = df.withColumn("event_type", F.lit("exames de imagem"))
    df = df.withColumn("case_type", F.col("TIPO_ATENDIMENTO"))
    df = df.withColumn("outcome", F.lit(None).cast("string"))
    df = df.withColumn("resource", F.lit(None).cast("string"))
    df = df.withColumn("especialidade", F.col("ESPECIALIDADE_MEDICO"))
    df = df.withColumn("location", F.lit(None).cast("string"))
    df = df.withColumn("source", F.lit("silver_exames_imagem"))

    # data pura de referência — DATA_HORA_PRESCRICAO, primeiro evento real
    # da cadeia (prescrição do exame). As colunas de data pura originais
    # (DIA, MES, MES_ANO) foram removidas na transformação Silver, não
    # sobrevivem para reaproveitamento — truncamento é a única fonte disponível
    df = df.withColumn("data_referencia", F.to_date(F.col("DATA_HORA_PRESCRICAO")))

    # acrescenta coluna da jornada completa
    df = df.withColumn(
        "case_id_jornada",
        F.coalesce(F.col("atend_internacao"), F.col("CD_ATENDIMENTO"))
    )

    # itera sobre a lista de eventos para construir os DataFrames
    df_resultado = None

    for coluna_timestamp, nome_atividade, coluna_resource in eventos:

        if coluna_resource is None:
            df_eventos = df.withColumn("resource", F.lit(None).cast("string"))
        else:
            df_eventos = df.withColumn("resource", F.col(coluna_resource))

        df_eventos = df_eventos.withColumn("activity", F.lit(nome_atividade)) \
                       .withColumnRenamed(coluna_timestamp, "timestamp") \
                       .withColumnRenamed("CD_ATENDIMENTO", "case_id") \
                       .select(
                           "case_id", "activity", "timestamp", "lifecycle",
                          "event_type", "case_type", "outcome", "resource",
                          "especialidade", "location", "source", "ano_mes",
                          "data_referencia", "case_id_jornada"
                       )
        
        if df_resultado is None:
            df_resultado = df_eventos
        else:
            df_resultado = df_resultado.unionByName(df_eventos)
    
    # ano_mes já vem íntegro de cada df_eventos — não recalculado
    return df_resultado

@dlt.table(
    name="gold_events_exames_laboratoriais",
    comment="Eventos do laboratório no schema canônico do event log"
)
def gold_events_exames_laboratoriais():

    # leitura da tabela silver_exames_laboratoriais — já traz ano_mes de lote (ADR-0018)
    df = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_exames_laboratoriais")

    # verifica correspondência de exames laboratoriais na emergência
    df_ponte = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_atendimento_emergencia") \
        .select("CD_ATENDIMENTO", "atend_internacao")

    df = df.join(df_ponte, on="CD_ATENDIMENTO", how="left")

    # lista de eventos
    eventos = [
        ("HR_PED_LAB",      "Pedido de Exame Laboratorial"),
        ("DT_COLETA",       "Coleta do Exame Laboratorial"),
        ("HR_LAUDO_LAB",    "Laudo do Exame Laboratorial"),
    ]

    # adiciona colunas fixas do schema canônico
    df = df.withColumn("lifecycle", F.lit("complete"))
    df = df.withColumn("event_type", F.lit("exames laboratoriais"))
    df = df.withColumn("case_type", F.lit("emergencia"))
    df = df.withColumn("outcome", F.lit(None).cast("string"))
    df = df.withColumn("resource", F.lit(None).cast("string"))
    df = df.withColumn("especialidade", F.lit(None).cast("string"))
    df = df.withColumn("location", F.lit(None).cast("string"))
    df = df.withColumn("source", F.lit("silver_exames_laboratoriais"))
    df = df.withColumn(
        "case_id_jornada",
        F.coalesce(F.col("atend_internacao"), F.col("CD_ATENDIMENTO"))
    )

    # data pura de referência — HR_PED_LAB, primeiro evento real da cadeia
    # (pedido do exame). Sem coluna de data pura separada nesta fonte;
    # nenhuma distorção do tipo "Aviso de Cirurgia" identificada aqui, então
    # o primeiro evento truncado é referência confiável
    df = df.withColumn("data_referencia", F.to_date(F.col("HR_PED_LAB")))

    # itera sobre a lista de eventos e cria os DataFrames
    df_resultado = None
    for coluna_timestamp, nome_atividade in eventos:
        df_evento = df.withColumn("activity", F.lit(nome_atividade)) \
                      .withColumnRenamed(coluna_timestamp, "timestamp") \
                      .withColumnRenamed("CD_ATENDIMENTO", "case_id") \
                      .select(
                          "case_id", "activity", "timestamp", "lifecycle",
                          "event_type", "case_type", "outcome", "resource",
                          "especialidade", "location", "source", "ano_mes",
                          "data_referencia", "case_id_jornada"
                      )
        
        if df_resultado is None:
            df_resultado = df_evento
        else:
            df_resultado = df_resultado.unionByName(df_evento)
    
    # ano_mes já vem íntegro de cada df_evento — não recalculado
    return df_resultado
                      
@dlt.table(
    name="gold_event_log",
    comment="Evento com a união de todas as tabelas gold_events"
)
def gold_event_log():

    # leitura das sete tabelas gold_events
    df_altas = dlt.read("gold_events_altas")
    df_cirurgias = dlt.read("gold_events_cirurgias")
    df_emergencia = dlt.read("gold_events_emergencia")
    df_imagem = dlt.read("gold_events_exames_imagem")
    df_laborarorio = dlt.read("gold_events_exames_laboratoriais")
    df_internacoes = dlt.read("gold_events_internacoes")
    df_movimentacoes = dlt.read("gold_events_movimentacoes")

    # UNION ALL com unionByName; só gold_events_movimentacoes tem activity_unidade,
    # então allowMissingColumns preenche com nulo nas outras seis fontes
    df = df_altas.unionByName(df_cirurgias, allowMissingColumns=True) \
                 .unionByName(df_emergencia, allowMissingColumns=True) \
                 .unionByName(df_imagem, allowMissingColumns=True) \
                 .unionByName(df_laborarorio, allowMissingColumns=True) \
                 .unionByName(df_internacoes, allowMissingColumns=True) \
                 .unionByName(df_movimentacoes, allowMissingColumns=True)

    # activity_unidade: nas movimentações traz a unidade no lugar do leito; nas demais fontes é igual a activity
    df = df.withColumn("activity_unidade", F.coalesce(F.col("activity_unidade"), F.col("activity")))
    
    # cálculo da duração de tempo entre cada evento
    janela_caso = Window.partitionBy("case_id")

    df = df.withColumn("duration_minutes", ((F.unix_timestamp(F.max("timestamp").over(janela_caso)) - 
                                           F.unix_timestamp(F.min("timestamp").over(janela_caso)))
                                           / 60).cast("int")
    )
    return df

@dlt.table(
    name="gold_case_attributes",
    comment="Evento com atributos de enriquecimento de análise para o event_log canônico (gold_event_log)"
)
def gold_case_attributes():

    # leitura das fontes
    df_epidemio = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_epidemio")
    df_emergencia = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_atendimento_emergencia")

    # DataFrame da internação
    df_internacao = df_epidemio.select(
        F.col("atendimento").alias("case_id"),
        F.col("tp_atendimento").alias("case_type"),
        F.col("idade"),
        F.col("sexo"),
        F.col("convenio"),
        F.col("especialidade"),
        F.col("cid_1_principal").alias("cid_principal"),
        F.col("motivo_alta"),
        F.lit(None).cast("string").alias("classificacao_risco"),
        F.col("tipo_internacao"),
        F.col("nr_dias"),
        F.col("qtd_passagens_uti"),
        F.col("PREVISAO_COMPLEXIDADE").alias("complexidade"),
        F.col("PREVISAO_GRUPO").alias("grupo_diagnostico"),
        F.col("cirurgia").alias("teve_cirurgia")
    )

    # Dataframe da emergência
    df_emergencia = df_emergencia.select(
        F.col("CD_ATENDIMENTO").alias("case_id"),
        F.lit("emergencia").alias("case_type"),
        F.col("IDADE").alias("idade"),
        F.col("SEXO").alias("sexo"),
        F.col("CONVENIO").alias("convenio"),
        F.col("ESPECIALIDADE").alias("especialidade"),
        F.col("CID").alias("cid_principal"),
        F.col("MOTIVO_ALTA").alias("motivo_alta"),
        F.col("COR_CLASSIF").alias("classificacao_risco"),
        F.lit(None).cast("string").alias("tipo_internacao"),
        F.lit(None).cast("string").alias("complexidade"),
        F.lit(None).cast("string").alias("grupo_diagnostico"),
        F.lit(None).cast("string").alias("teve_cirurgia"),
        F.lit(None).cast("int").alias("nr_dias"),
        F.lit(None).cast("int").alias("qtd_passagens_uti")
    )

    # UNION ALL com unionByName
    df = df_internacao.unionByName(df_emergencia)

    return df

@dlt.table(
    name="gold_data_quality",
    comment="Tabela sobre a qualidade dos dados com medição da cobertura dos timestamps"
)
def gold_data_quality():

    # leitura do gold_event_log
    df = dlt.read("gold_event_log")
    
    # cálculo da cobertura de timestamp por paciente
    df_atividade = df.groupby("source", "activity") \
                     .agg(F.count("*").alias("total"),
                          F.count("timestamp").alias("registros_com_timestamp"),
                          F.round((F.count("timestamp") / F.count("*") * 100), 2).alias("cobertura_perc")) \
                     .withColumn("registros_sem_timestamp", F.col("total") - F.col("registros_com_timestamp")) \
                     .withColumn("data_referencia", F.current_date()) \
                     .withColumn("nivel", F.lit("atividade")) \
                     .withColumnRenamed("source", "fonte") \
                     .withColumnRenamed("activity", "atividade")
    
    # agrupamento de casos nulos
    df_caso = df.groupby("case_id") \
                .agg(F.min(F.col("timestamp").isNull().cast("int")).alias("tem_timestamp_nulo"))
    
    # agrupamento dos resultados globais
    df_global = df_caso.agg(
        F.sum((F.col("tem_timestamp_nulo") == 0).cast("int")).alias("registros_com_timestamp"),
        F.sum((F.col("tem_timestamp_nulo") == 1).cast("int")).alias("registros_sem_timestamp"),
        F.count("*").alias("total")
    ) \
    .withColumn("cobertura_perc", F.round(F.col("registros_com_timestamp") / F.col("total") * 100, 2)) \
    .withColumn("data_referencia", F.current_date()) \
    .withColumn("nivel", F.lit("caso")) \
    .withColumn("fonte", F.lit(None).cast("string")) \
    .withColumn("atividade", F.lit(None).cast("string"))
    
    df = df_atividade.unionByName(df_global)
    return df

@dlt.table(
    name="gold_patient_journey",
    comment="Jornada completa do paciente cross-source com timestamps de transição entre etapas"
)
def gold_patient_journey():
    
    # leitura das tabelas silvers
    df_emerg = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_atendimento_emergencia")
    df_intern = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_internacoes")
    df_cirug = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_cirurgias")
    df_movim = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_movimentacoes")
    df_altas = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_altas")

    # seleção das colunas necessárias na tabela da emergência
    df_emerg = df_emerg.select(
        F.col("CD_ATENDIMENTO"),
        F.col("CD_PACIENTE"),
        F.col("DT_ATENDIMENTO"),
        F.col("DT_HR_TOTEM_RECEP").alias("ts_chegada"),
        F.col("DT_HR_ALTA").alias("ts_alta_emergencia"),
        F.col("fl_conversao"),
        F.col("fl_evasao"),
        F.col("atend_internacao"),
        F.col("ESPECIALIDADE").alias("especialidade_emergencia")
    )

    # seleção das colunas necessárias na tabela de internações
    df_intern = df_intern.select(
        F.col("CD_INTERNACAO"),
        F.col("COD_PACIENTE").alias("CD_PACIENTE"),
        F.col("DT_HR_ATENDIMENTO").alias("ts_entrada_internacao"),
        F.col("DT_HR_ALTA").alias("ts_alta_internacao"),
        F.col("ORIGEM_ATEND"),
        F.col("ESPECIALID_ATEND").alias("especialidade_internacao"),
        F.col("UNIDADE").alias("unidade_leito_inicial")
    )

    # filtra apenas consultas da emergência convertida, usando left_anti para isolar internações sem origem na emergência
    df_emerg_convertida = df_emerg.filter(F.col("fl_conversao") == 1)
    df_intern_direta = df_intern.join(
        df_emerg_convertida,
        on=(df_intern["CD_INTERNACAO"] == df_emerg_convertida["atend_internacao"]),
        how="left_anti"
    )
    # alinhamento de schema
    df_intern_direta = df_intern_direta \
        .withColumn("CD_ATENDIMENTO", F.lit(None).cast("string")) \
        .withColumn("DT_ATENDIMENTO", F.lit(None).cast("timestamp")) \
        .withColumn("ts_chegada", F.lit(None).cast("timestamp")) \
        .withColumn("ts_alta_emergencia", F.lit(None).cast("timestamp")) \
        .withColumn("fl_conversao", F.lit(0)) \
        .withColumn("fl_evasao", F.lit(0)) \
        .withColumn("atend_internacao", F.lit(None).cast("string")) \
        .withColumn("especialidade_emergencia", F.lit(None).cast("string"))

    
    # seleção das colunas necessárias na tabela de cirurgias
    df_cirug = df_cirug.select(
        F.col("ATENDIMENTO").alias("CD_INTERNACAO"),
        F.col("CD_PACIENTE"),
        F.col("DATA_INICIO_CIRURGIA").alias("DT_CIRURGIA"),
        F.col("DT_HR_ENTRADA_SALA_CIRURG").alias("ts_entrada_cirurgia"),
        F.col("DT_HR_SAIDA_SALA_CIRURG").alias("ts_saida_cirurgia"),
        F.col("SN_PRINCIPAL"),
        F.col("ESPECIALIDADE").alias("especialidade_cirurgia")
    )

    # cirurgias de internação (CD_INTERNACAO existe em silver_internacoes)
    # filtra apenas o procedimento principal — evita fan-out quando há múltiplos procedimentos na mesma internação
    df_cirug_internacao = df_cirug.join(
        df_intern.select("CD_INTERNACAO"),
        on="CD_INTERNACAO",
        how="inner"
    ).filter(F.col("SN_PRINCIPAL") == "SIM")

    # desempata por CD_AVISO_CIRURGIA quando há múltiplos SN_PRINCIPAL='SIM' na mesma internação
    janela_principal = Window.partitionBy("CD_INTERNACAO").orderBy(F.col("DT_CIRURGIA").desc_nulls_last())
    df_cirug_internacao = df_cirug_internacao \
        .withColumn("_rn", F.row_number().over(janela_principal)) \
        .filter(F.col("_rn") == 1) \
        .drop("_rn", "CD_PACIENTE", "DT_CIRURGIA", "SN_PRINCIPAL")

    # cirurgias ambulatoriais (CD_INTERNACAO não existe em silver_internacoes)
    # filtra apenas o procedimento principal — mesmo cuidado do bloco de internação
    df_cirug_ambulatorial = df_cirug.join(
        df_intern.select("CD_INTERNACAO"),
        on="CD_INTERNACAO",
        how="left_anti"
    ).filter(F.col("SN_PRINCIPAL") == "SIM")

    # join de cirurgias ambulatoriais com emergência via CD_PACIENTE + janela temporal
    df_cirug_ambulatorial = df_cirug_ambulatorial.join(
        df_emerg.select("CD_ATENDIMENTO", "CD_PACIENTE", "DT_ATENDIMENTO"),
        on=(
            (df_cirug_ambulatorial["CD_PACIENTE"] == df_emerg["CD_PACIENTE"]) &
            (df_cirug_ambulatorial["DT_CIRURGIA"] >= df_emerg["DT_ATENDIMENTO"]) &
            (df_cirug_ambulatorial["DT_CIRURGIA"] <= F.date_add(df_emerg["DT_ATENDIMENTO"], 1))
        ),
        how="inner"
    ).drop(df_emerg["CD_PACIENTE"], "DT_ATENDIMENTO", "SN_PRINCIPAL") \
     .withColumnRenamed("CD_ATENDIMENTO", "CD_ATENDIMENTO_AMBULATORIAL")

    # desempate por episódio de emergência
    janela_principal_amb = Window.partitionBy("CD_ATENDIMENTO_AMBULATORIAL").orderBy(F.col("DT_CIRURGIA").desc_nulls_last())
    df_cirug_ambulatorial = df_cirug_ambulatorial \
        .withColumn("_rn", F.row_number().over(janela_principal_amb)) \
        .filter(F.col("_rn") == 1) \
        .drop("_rn", "DT_CIRURGIA")

    # seleção das colunas necessárias na tabela de movimentações
    df_movim = df_movim.select(
        F.col("CD_INTERNACAO"),
        F.col("TIPO").alias("tipo_movimentacao"),
        F.col("ORIGEM").alias("origem_movimentacao"),
        F.col("DESTINO").alias("destino_movimentacao"),
        F.col("UNIDADE").alias("unidade_movimentacao"),
        F.col("DT_HR_MOVIMENTACAO")
    )

    # deduplica transferências: TRANSFER. DE e TRANSFER. PARA descrevem o mesmo
    # evento físico, registrado duas vezes na origem (mesmo critério de gold_events_movimentacoes)
    df_movim = df_movim.dropDuplicates(
    ["CD_INTERNACAO", "DT_HR_MOVIMENTACAO", "origem_movimentacao", "destino_movimentacao"]
    )

    # seleção das colunas necessárias na tabela de altas
    df_altas = df_altas.select(
        F.col("ATENDIMENTO").alias("CD_INTERNACAO"),
        F.col("DT_HR_ALTA_MEDICA").alias("ts_alta_medica"),
        F.col("DT_HR_ALTA_FINAL").alias("ts_alta_final")
    )

    # join entre as tabelas da emergência e internação — via atend_internacao (chave curada)
    # left join a partir do df_emerg completo: quem não converteu tem atend_internacao nula
    # e naturalmente não encontra correspondência, preservando a linha na jornada
    df_emerg_intern = df_emerg.join(
        df_intern,
        on=(df_emerg["atend_internacao"] == df_intern["CD_INTERNACAO"]),
        how="left"
    ).drop(df_intern["CD_PACIENTE"])

    # união dos blocos de internação direta com conversões (jornada completa da internação pelas duas vias de entrada: emergência e eletiva)
    df_emerg_intern = df_emerg_intern.unionByName(df_intern_direta)

    # prefixos de leito UTI
    uti_prefixos = ["UTIA1", "UTIA2", "UTIB", "UCO", "UNP"]

    # entrada na UTI (destino é leito de UTI)
    condicao_entrada_uti = None
    for prefixo in uti_prefixos:
        cond = F.col("destino_movimentacao").startswith(prefixo)
        if condicao_entrada_uti is None:
            condicao_entrada_uti = cond
        else:
            condicao_entrada_uti = condicao_entrada_uti | cond

    # saída real da UTI (origem é leito de UTI e destino não)
    condicao_saida_uti = None
    for prefixo in uti_prefixos:
        cond = F.col("origem_movimentacao").startswith(prefixo)
        if condicao_saida_uti is None:
            condicao_saida_uti = cond
        else:
            condicao_saida_uti = condicao_saida_uti | cond
    condicao_saida_uti = condicao_saida_uti & ~condicao_entrada_uti

    # DataFrame para a primeira entrada na UTI
    df_primeira_entrada_uti = df_movim.filter(condicao_entrada_uti) \
        .groupBy("CD_INTERNACAO") \
        .agg(F.min("DT_HR_MOVIMENTACAO").alias("ts_primeira_entrada_uti"))
    
    # DataFrame para a saída da UTI
    df_ultima_saida_uti = df_movim.filter(condicao_saida_uti) \
        .groupBy("CD_INTERNACAO") \
        .agg(F.max("DT_HR_MOVIMENTACAO").alias("ts_ultima_saida_uti"))

    # origem é unidade de UTI? coalesce evita resultado nulo quando ORIGEM vem vazia (ex: admissão direta na UTI, tipo INTERNACAO)
    origem_e_uti = None
    for prefixo in uti_prefixos:
        cond = F.coalesce(F.col("origem_movimentacao").startswith(prefixo), F.lit(False))
        origem_e_uti = cond if origem_e_uti is None else (origem_e_uti | cond)

    # DataFrame para contagem de passagens na UTI: só conta entrada vinda de FORA da UTI
    # Transferência entre unidades de UTI (ex: UTIA1 → UTIB) não é nova passagem
    df_qtd_passagens_uti = df_movim.filter(condicao_entrada_uti & ~origem_e_uti) \
        .groupBy("CD_INTERNACAO") \
        .agg(F.count("DT_HR_MOVIMENTACAO").alias("qtd_passagens_uti"))
    
    # DataFrame de entradas: só entrada vinda de FORA da UTI (transferência entre unidades não abre novo intervalo, senão a duração soma em dobro)
    df_entradas = df_movim.filter(condicao_entrada_uti & ~origem_e_uti) \
        .select("CD_INTERNACAO", F.col("DT_HR_MOVIMENTACAO").alias("ts_entrada"))

    # DataFrame de saídas
    df_saidas = df_movim.filter(condicao_saida_uti) \
        .select("CD_INTERNACAO", F.col("DT_HR_MOVIMENTACAO").alias("ts_saida"))
    
    # DataFrame do tempo de duração em UTI (minutos)
    df_duracao_uti = df_entradas.join(df_saidas, on="CD_INTERNACAO", how="left") \
        .filter(F.col("ts_saida") > F.col("ts_entrada")) \
        .groupBy("CD_INTERNACAO", "ts_entrada") \
        .agg(F.min("ts_saida").alias("ts_saida_correspondente")) \
        .withColumn("duracao_min", (F.unix_timestamp("ts_saida_correspondente") - F.unix_timestamp("ts_entrada")) / 60) \
        .groupBy("CD_INTERNACAO") \
        .agg(F.round(F.sum("duracao_min"), 0).cast("int").alias("duracao_total_uti_min"))
    
    # DataFrame sobre a jornada com internação em passagens pela UTI
    df_journey = df_emerg_intern \
        .join(df_primeira_entrada_uti, on="CD_INTERNACAO", how="left") \
        .join(df_ultima_saida_uti, on="CD_INTERNACAO", how="left") \
        .join(df_qtd_passagens_uti, on="CD_INTERNACAO", how="left") \
        .join(df_duracao_uti, on="CD_INTERNACAO", how="left")
    
    # unidades extras para exclusão do primeiro movimento de leito
    unidades_extras = ["BERCARIO - ALOJAMENTO CONJUNTO", "HEMODINAMICA", "OBSERVACAO PA", "EXTRA INTERNACAO"]


    # movimentações SEM deduplicar: nos pares TRANSFER. DE / TRANSFER. PARA a UNIDADE difere entre as duas linhas (973 de 973 pares em mar/2026), e dropDuplicates
    # mantém uma delas ao acaso. Para saber o primeiro leito real é preciso as duas linhas
    df_movim_bruta = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_movimentacoes")
    
    # DataFrame com o timestamp do primeiro leito físico real (ignora unidades virtuais, registros de ALTA e transferencia PARA, que não são entrada em leito)
    df_primeiro_leito = df_movim_bruta.filter(
        ~F.col("UNIDADE").isin(unidades_extras) &
        (F.coalesce(F.col("TIPO"), F.lit("")) != "ALTA") &
        (F.coalesce(F.col("TIPO"), F.lit("")) != "TRANSFER. PARA")
    ).groupBy("CD_INTERNACAO") \
     .agg(F.min(F.struct("DT_HR_MOVIMENTACAO", "UNIDADE")).alias("primeiro_leito")) \
     .select(
         "CD_INTERNACAO",
         F.col("primeiro_leito.DT_HR_MOVIMENTACAO").alias("ts_primeiro_leito"),
         F.col("primeiro_leito.UNIDADE").alias("unidade_primeiro_leito")
         )


    # janela por internação, da movimentação mais antiga para a mais recente
    janela_primeiro_leito_real = Window.partitionBy("CD_INTERNACAO").orderBy(F.col("DT_HR_MOVIMENTACAO").asc())

    # destino é leito de UTI? mesma lista de prefixos do has_uti (uti_prefixos), em regex: ^(UTIA1|UTIA2|...)
    # coalesce transforma o nulo (destino vazio, como na ALTA) em False
    destino_e_uti = F.coalesce(F.col("DESTINO").rlike("^(" + "|".join(uti_prefixos) + ")"), F.lit(False))

    # primeira movimentação em unidade real: descarta as unidades virtuais (unidades_extras), e os registros de ALTA, numera por internação e fica com a primeira (_rn = 1)
    df_internou_uti_mov = df_movim_bruta \
        .filter(~F.coalesce(F.col("UNIDADE"), F.lit("")).isin(unidades_extras) & (F.coalesce(F.col("TIPO"), F.lit("")) != "ALTA")) \
        .withColumn("_rn", F.row_number().over(janela_primeiro_leito_real)) \
        .filter(F.col("_rn") == 1) \
        .select("CD_INTERNACAO", destino_e_uti.alias("internou_uti_mov"))

    # internação registrada direto em leito de UTI, sem transferência: lê o LEITO da própria
    # silver_internacoes. Cobre o caso em que a UTI nunca aparece como destino de movimentação
    # silver_internacoes tem 1 linha por CD_INTERNACAO (deduplicada), então o join não multiplica linhas
    df_internou_uti_leito = spark.read.table("hospital_santa_rosa.silver_fluxo.silver_internacoes") \
        .select(
            "CD_INTERNACAO",
            # mesma lista uti_prefixos; nulo (leito vazio) vira False
            F.coalesce(F.col("LEITO").rlike("^(" + "|".join(uti_prefixos) + ")"), F.lit(False)).alias("internou_uti_leito")
        )

    # DataFrame da jornada com junção das tabelas de cirurgias, movimentações e altas
    df_journey = df_journey \
        .join(df_cirug_internacao, on="CD_INTERNACAO", how="left") \
        .join(
            df_cirug_ambulatorial
                .drop("CD_INTERNACAO", "CD_PACIENTE")
                .withColumnRenamed("ts_entrada_cirurgia", "ts_entrada_cirurgia_amb")
                .withColumnRenamed("ts_saida_cirurgia", "ts_saida_cirurgia_amb")
                .withColumnRenamed("especialidade_cirurgia", "especialidade_cirurgia_amb"),
            on=F.col("CD_ATENDIMENTO") == F.col("CD_ATENDIMENTO_AMBULATORIAL"),
            how="left"
        ) \
        .withColumn("ts_entrada_cirurgia",
            F.coalesce(F.col("ts_entrada_cirurgia"), F.col("ts_entrada_cirurgia_amb"))) \
        .withColumn("ts_saida_cirurgia",
            F.coalesce(F.col("ts_saida_cirurgia"), F.col("ts_saida_cirurgia_amb"))) \
        .withColumn("especialidade_cirurgia",
            F.coalesce(F.col("especialidade_cirurgia"), F.col("especialidade_cirurgia_amb"))) \
        .drop("ts_entrada_cirurgia_amb", "ts_saida_cirurgia_amb", "especialidade_cirurgia_amb", "CD_ATENDIMENTO_AMBULATORIAL") \
        .join(df_altas, on="CD_INTERNACAO", how="left") \
        .join(df_primeiro_leito, on="CD_INTERNACAO", how="left") \
        .join(df_internou_uti_mov, on="CD_INTERNACAO", how="left") \
        .join(df_internou_uti_leito, on="CD_INTERNACAO", how="left")
    
    # adiciona colunas ao DataFrame da jornada
    df_journey = df_journey \
        .withColumn("has_uti", F.col("qtd_passagens_uti").isNotNull() & (F.col("qtd_passagens_uti") > 0)) \
        .withColumn("internou_em_uti", F.coalesce(F.col("internou_uti_mov"), F.lit(False)) | F.coalesce(F.col("internou_uti_leito"), F.lit(False))) \
        .withColumn("qtd_reentradas_uti", F.greatest(F.coalesce(F.col("qtd_passagens_uti"), F.lit(0)) - 1, F.lit(0))) \
        .withColumn("has_cirurgia", F.col("ts_entrada_cirurgia").isNotNull()) \
        .withColumn("ano_mes", F.date_format(F.coalesce(F.col("DT_ATENDIMENTO"), F.col("ts_entrada_internacao")), "yyyy-MM")) \
        .withColumn("ts_fim_emergencia", F.coalesce(F.col("ts_alta_emergencia"), F.when(F.col("fl_conversao") == 1, F.col("ts_entrada_internacao")))) \
        .withColumn("origem_fim_emergencia", F.when(F.col("ts_alta_emergencia").isNotNull(), F.lit("alta"))
                                                    .when(F.col("ts_fim_emergencia").isNotNull(), F.lit("internacao"))
                                                    .when(F.col("CD_ATENDIMENTO").isNotNull(), F.lit("sem_alta_registrada"))) \
        .withColumn("duracao_emergencia_min",
                    (F.unix_timestamp(F.col("ts_fim_emergencia")) - F.unix_timestamp(F.col("ts_chegada"))) / 60) \
        .withColumn("duracao_emergencia_internacao_min", (F.unix_timestamp("ts_entrada_internacao") - F.unix_timestamp("ts_chegada")) / 60) \
        .withColumn("duracao_internacao_cirurgia_min", (F.unix_timestamp("ts_entrada_cirurgia") - F.unix_timestamp("ts_entrada_internacao")) / 60) \
        .withColumn("duracao_cirurgia_leito_min", (F.unix_timestamp("ts_primeiro_leito") - F.unix_timestamp("ts_saida_cirurgia")) / 60) \
        .withColumn("duracao_total_min", (F.unix_timestamp(F.coalesce(F.col("ts_alta_final"), F.col("ts_alta_emergencia"))) - F.unix_timestamp(F.coalesce(F.col("ts_chegada"), F.col("ts_entrada_internacao")))) / 60)

    # classificação das jornadas
    df_journey = df_journey.withColumn(
        "journey_type",
        F.when(
            F.col("CD_ATENDIMENTO").isNotNull() & (F.col("fl_conversao") == 0) & F.col("ts_entrada_cirurgia").isNull(),
            F.lit("atendimento_emergencia")
        ).when(
            F.col("CD_ATENDIMENTO").isNotNull() & (F.col("fl_conversao") == 0) & F.col("ts_entrada_cirurgia").isNotNull(),
            F.lit("cirurgia_ambulatorial")
        ).when(
            F.col("CD_ATENDIMENTO").isNotNull() & (F.col("fl_conversao") == 1) & F.col("ts_entrada_cirurgia").isNull(),
            F.lit("internacao_clinica")
        ).when(
            F.col("CD_ATENDIMENTO").isNotNull() & (F.col("fl_conversao") == 1) & F.col("ts_entrada_cirurgia").isNotNull(),
            F.lit("internacao_cirurgica_emergencia")
        ).when(
            F.col("CD_ATENDIMENTO").isNull() & F.col("ts_entrada_cirurgia").isNotNull(),
            F.lit("internacao_cirurgica_eletiva")
        ).otherwise(F.lit("internacao_clinica_direta"))
    )

    return df_journey.select(
        F.col("CD_ATENDIMENTO").alias("cd_atendimento"),
        F.col("CD_INTERNACAO").alias("cd_internacao"),
        F.col("CD_PACIENTE").alias("cd_paciente"),
        "journey_type",
        "ano_mes",
        "fl_conversao",
        "fl_evasao",
        "has_cirurgia",
        "has_uti",
        "internou_em_uti",
        "qtd_passagens_uti",
        "qtd_reentradas_uti",
        "duracao_total_uti_min",
        "ts_chegada",
        "ts_entrada_internacao",
        "ts_entrada_cirurgia",
        "ts_saida_cirurgia",
        "ts_primeiro_leito",
        "unidade_primeiro_leito",
        "unidade_leito_inicial",
        "ts_primeira_entrada_uti",
        "ts_ultima_saida_uti",
        "ts_alta_medica",
        "ts_alta_final",
        F.col("ORIGEM_ATEND").alias("origem_atendimento"),
        "duracao_emergencia_internacao_min",
        "duracao_internacao_cirurgia_min",
        "duracao_cirurgia_leito_min",
        "duracao_total_min",
        "especialidade_emergencia",
        "especialidade_internacao",
        "especialidade_cirurgia",
        "ts_alta_emergencia",
        "duracao_emergencia_min",
        "origem_fim_emergencia"
    )